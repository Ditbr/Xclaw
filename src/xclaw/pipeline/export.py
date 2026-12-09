"""Build and retain generated documents using the standard library."""

from __future__ import annotations

import csv
import json
import os
import re
from io import BytesIO, StringIO
from itertools import zip_longest
from stat import S_ISDIR, S_ISREG
from tempfile import NamedTemporaryFile
from threading import RLock
from time import time
from typing import TYPE_CHECKING
from unicodedata import category, east_asian_width
from uuid import uuid4
from xml.sax.saxutils import escape, quoteattr
from zipfile import ZIP_DEFLATED, ZipFile
from zlib import compress

if TYPE_CHECKING:
    from collections.abc import Collection
    from pathlib import Path

    from xclaw.config import Settings
    from xclaw.storage.db import Database

EXPORT_FORMATS = frozenset({".md", ".txt", ".csv", ".json", ".docx", ".xlsx", ".pptx", ".pdf"})
MAX_ARTIFACT_BYTES = 3_500_000
_STEM_LIMIT = 60  # Leave room for the suffix and collision handling within 255 UTF-8 bytes.
_RESERVED_NAME = re.compile(r"(?i)(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)")
_XML_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_TABLE_RULE = re.compile(r":?-{3,}:?")
_HEADING = re.compile(r"^(#{1,3})[ \t]+(.+)$")
_BULLET = re.compile(r"^[-*+][ \t]+(.+)$")
_ARTIFACT_LOCK = RLock()
LATEST_IMAGE_PREFIX = "chat_latest_image:"

_PACKAGE = "http://schemas.openxmlformats.org/package/2006"
_OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006"
_REL = f"{_OFFICE}/relationships"
_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_MIME = "application/vnd.openxmlformats-officedocument"


def _extension(fmt: str) -> str:
    extension = "." + fmt.strip().lower().removeprefix(".")
    if extension not in EXPORT_FORMATS:
        raise ValueError(
            "Unsupported file format. Choose from: " + ", ".join(sorted(EXPORT_FORMATS))
        )
    return extension


def sanitize_export_filename(filename: str, fmt: str = "") -> tuple[str, str]:
    name = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    name = "".join(
        "_" if char in '<>:"|?*' else char
        for char in name
        if category(char) not in {"Cc", "Cf", "Cs"}
    ).strip()
    if name.lower() in EXPORT_FORMATS:
        name = "generated" + name
    name = name.strip(" .")
    stem, dot, suffix = name.rpartition(".")
    fmt = fmt.strip()
    extension = _extension(fmt or suffix) if fmt or dot else ".md"
    stem = (stem if dot else name).replace("..", "_").strip(" .")
    if _RESERVED_NAME.match(stem):
        stem = f"_{stem}"
    return f"{stem[:_STEM_LIMIT].rstrip(' .') or 'generated'}{extension}", extension


def _pipe_cells(line: str) -> list[str]:
    line = line.strip().removeprefix("|")
    if line.endswith("|") and not line.endswith(r"\|"):
        line = line[:-1]
    return [cell.replace(r"\|", "|").strip() for cell in re.split(r"(?<!\\)\|", line)]


def _markdown_table(lines: list[str], start: int) -> tuple[list[list[str]], int]:
    if start + 1 >= len(lines) or "|" not in lines[start] or "|" not in lines[start + 1]:
        return [], start
    header, rule = _pipe_cells(lines[start]), _pipe_cells(lines[start + 1])
    if len(header) != len(rule) or not all(_TABLE_RULE.fullmatch(cell) for cell in rule):
        return [], start
    rows = [header]
    index = start + 2
    while index < len(lines) and "|" in lines[index]:
        cells = _pipe_cells(lines[index])
        if len(cells) != len(header):
            break
        rows.append(cells)
        index += 1
    return rows, index


def _xml_text(text: str) -> str:
    return escape(_XML_ILLEGAL.sub("", text))


def _relationships(*links: tuple[str, str, str]) -> str:
    entries = "".join(
        f'<Relationship Id="{identifier}" Type="{kind}" Target="{target}"/>'
        for identifier, kind, target in links
    )
    return f'<Relationships xmlns="{_PACKAGE}/relationships">{entries}</Relationships>'


def _office_package(
    main: str,
    title: str,
    parts: dict[str, tuple[str, str]],
    relationships: dict[str, str],
) -> bytes:
    core_path = "docProps/core.xml"
    parts[core_path] = (
        "application/vnd.openxmlformats-package.core-properties+xml",
        f'<cp:coreProperties xmlns:cp="{_PACKAGE}/metadata/core-properties" '
        f'xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>{_xml_text(title)}</dc:title>'
        "</cp:coreProperties>",
    )
    overrides = "".join(
        f'<Override PartName="/{path}" ContentType="{mime}"/>' for path, (mime, _) in parts.items()
    )
    content_types = (
        f'<Types xmlns="{_PACKAGE}/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.'
        f'relationships+xml"/>{overrides}</Types>'
    )
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr(
            "_rels/.rels",
            _relationships(
                ("rId1", f"{_REL}/officeDocument", main),
                ("rId2", f"{_PACKAGE}/relationships/metadata/core-properties", core_path),
            ),
        )
        for path, (_, xml) in parts.items():
            archive.writestr(path, xml)
        for path, xml in relationships.items():
            archive.writestr(path, xml)
    return output.getvalue()


def _word_paragraph(text: str, properties: str = "") -> str:
    return f'<w:p>{properties}<w:r><w:t xml:space="preserve">{_xml_text(text)}</w:t></w:r></w:p>'


def _word_table(rows: list[list[str]]) -> str:
    width = max(1, 9000 // len(rows[0]))
    grid = f'<w:gridCol w:w="{width}"/>' * len(rows[0])
    borders = "".join(
        f'<w:{edge} w:val="single" w:sz="4" w:color="auto"/>'
        for edge in ("top", "left", "bottom", "right", "insideH", "insideV")
    )
    body = []
    for row in rows:
        cells = "".join(
            f'<w:tc><w:tcPr><w:tcW w:w="{width}" w:type="dxa"/></w:tcPr>'
            f"{_word_paragraph(cell)}</w:tc>"
            for cell in row
        )
        body.append(f"<w:tr>{cells}</w:tr>")
    return (
        f"<w:tbl><w:tblPr><w:tblBorders>{borders}</w:tblBorders></w:tblPr>"
        f"<w:tblGrid>{grid}</w:tblGrid>{''.join(body)}</w:tbl>"
    )


def _docx(content: str, title: str) -> bytes:
    lines = content.splitlines()
    body = []
    index = 0
    while index < len(lines):
        rows, next_index = _markdown_table(lines, index)
        if rows:
            body.append(_word_table(rows))
            index = next_index
            continue
        line = lines[index].strip()
        index += 1
        if heading := _HEADING.fullmatch(line):
            level = len(heading[1])
            props = f'<w:pPr><w:pStyle w:val="Heading{level}"/></w:pPr>'
            body.append(_word_paragraph(heading[2], props))
        elif bullet := _BULLET.fullmatch(line):
            props = '<w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr>'
            body.append(_word_paragraph(bullet[1], props))
        elif line:
            body.append(_word_paragraph(line))

    styles = "".join(
        f'<w:style w:type="paragraph" w:styleId="Heading{level}">'
        f'<w:name w:val="heading {level}"/><w:basedOn w:val="Normal"/>'
        f'<w:next w:val="Normal"/><w:qFormat/>'
        f'<w:pPr><w:keepNext/><w:outlineLvl w:val="{level - 1}"/></w:pPr>'
        f'<w:rPr><w:b/><w:sz w:val="{size}"/></w:rPr></w:style>'
        for level, size in enumerate((36, 30, 26), 1)
    )
    main = "word/document.xml"
    parts = {
        main: (
            f"{_MIME}.wordprocessingml.document.main+xml",
            f'<w:document xmlns:w="{_W}"><w:body>{"".join(body) or "<w:p/>"}</w:body></w:document>',
        ),
        "word/styles.xml": (
            f"{_MIME}.wordprocessingml.styles+xml",
            f'<w:styles xmlns:w="{_W}"><w:style w:type="paragraph" w:default="1" '
            f'w:styleId="Normal"><w:name w:val="Normal"/></w:style>{styles}</w:styles>',
        ),
        "word/numbering.xml": (
            f"{_MIME}.wordprocessingml.numbering+xml",
            f'<w:numbering xmlns:w="{_W}"><w:abstractNum w:abstractNumId="0"><w:lvl w:ilvl="0">'
            '<w:start w:val="1"/><w:numFmt w:val="bullet"/><w:lvlText w:val="•"/>'
            '<w:lvlJc w:val="left"/><w:pPr><w:ind w:left="720" w:hanging="360"/></w:pPr>'
            '</w:lvl></w:abstractNum><w:num w:numId="1"><w:abstractNumId w:val="0"/>'
            "</w:num></w:numbering>",
        ),
    }
    return _office_package(
        main,
        title,
        parts,
        {
            "word/_rels/document.xml.rels": _relationships(
                ("rId1", f"{_REL}/styles", "styles.xml"),
                ("rId2", f"{_REL}/numbering", "numbering.xml"),
            ),
        },
    )


def _column_name(number: int) -> str:
    name = ""
    while number:
        number, letter = divmod(number - 1, 26)
        name = chr(ord("A") + letter) + name
    return name


def _xlsx(rows: list[list[str]], title: str) -> bytes:
    name = re.sub(r"[\[\]:*?/\\]", "_", _XML_ILLEGAL.sub("", title))
    name = name.strip()[:31].strip("'").strip() or "Sheet1"
    # "History" is reserved by Excel.
    if name.casefold() == "history":
        name = "History_"
    strings: dict[str, int] = {}
    sheet = []
    count = 0
    for row_number, row in enumerate(rows, 1):
        if row_number > 1_048_576 or len(row) > 16_384:
            raise ValueError("Spreadsheet exceeds Excel's row or column limit")
        cells = []
        for column, value in enumerate(row, 1):
            if len(value) > 32_767:
                raise ValueError("Spreadsheet cell exceeds Excel's text limit")
            index = strings.setdefault(value, len(strings))
            count += 1
            reference = f"{_column_name(column)}{row_number}"
            cells.append(f'<c r="{reference}" t="s"><v>{index}</v></c>')
        sheet.append(f'<row r="{row_number}">{"".join(cells)}</row>')
    shared_strings = "".join(
        f'<si><t xml:space="preserve">{_xml_text(value)}</t></si>' for value in strings
    )
    main = "xl/workbook.xml"
    parts = {
        main: (
            f"{_MIME}.spreadsheetml.sheet.main+xml",
            f'<workbook xmlns="{_S}" xmlns:r="{_REL}"><sheets>'
            f'<sheet name={quoteattr(name)} sheetId="1" r:id="rId1"/></sheets></workbook>',
        ),
        "xl/sharedStrings.xml": (
            f"{_MIME}.spreadsheetml.sharedStrings+xml",
            f'<sst xmlns="{_S}" count="{count}" uniqueCount="{len(strings)}">'
            f"{shared_strings}</sst>",
        ),
        "xl/worksheets/sheet1.xml": (
            f"{_MIME}.spreadsheetml.worksheet+xml",
            f'<worksheet xmlns="{_S}"><sheetData>{"".join(sheet)}</sheetData></worksheet>',
        ),
    }
    return _office_package(
        main,
        title,
        parts,
        {
            "xl/_rels/workbook.xml.rels": _relationships(
                ("rId1", f"{_REL}/worksheet", "worksheets/sheet1.xml"),
                ("rId2", f"{_REL}/sharedStrings", "sharedStrings.xml"),
            ),
        },
    )


def _slide_sections(content: str, title: str) -> list[tuple[str, list[str]]]:
    slides = []
    heading = ""
    body: list[str] = []
    for line in content.splitlines():
        line = line.strip()
        if line == "---" or line.startswith("## "):
            if heading or body:
                slides.append((heading or title or f"Slide {len(slides) + 1}", body))
                if len(slides) == 30:
                    return slides
            heading = line[3:].strip() if line.startswith("## ") else ""
            body = []
        elif line.startswith("# ") and not heading and not body:
            heading = line[2:].strip()
        elif line:
            body.append(line)
    if heading or body or not slides:
        slides.append((heading or title or f"Slide {len(slides) + 1}", body))
    return slides


def _shape_tree(shapes: str = "") -> str:
    return (
        '<p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/>'
        f"</p:nvGrpSpPr><p:grpSpPr/>{shapes}</p:spTree>"
    )


def _slide_text_box(
    identifier: int,
    name: str,
    lines: list[str],
    *,
    y: int,
    height: int,
    font: int,
) -> str:
    paragraphs = (
        "".join(
            f'<a:p><a:r><a:rPr sz="{font}"/><a:t>{_xml_text(line)}</a:t></a:r></a:p>'
            for line in lines
        )
        or "<a:p/>"
    )
    return (
        f'<p:sp><p:nvSpPr><p:cNvPr id="{identifier}" name="{name}"/>'
        '<p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr><p:spPr>'
        f'<a:xfrm><a:off x="457200" y="{y}"/><a:ext cx="11277600" cy="{height}"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom><a:noFill/></p:spPr>'
        f'<p:txBody><a:bodyPr wrap="square"><a:normAutofit/></a:bodyPr><a:lstStyle/>'
        f"{paragraphs}</p:txBody></p:sp>"
    )


def _slide_theme() -> str:
    colors = {
        "dk1": "141414",
        "lt1": "FFFFFF",
        "dk2": "203040",
        "lt2": "F2F3F5",
        "accent1": "2578A0",
        "accent2": "CA6135",
        "accent3": "598659",
        "accent4": "765598",
        "accent5": "268578",
        "accent6": "BC4557",
        "hlink": "0563C1",
        "folHlink": "954F72",
    }
    scheme = "".join(
        f'<a:{key}><a:srgbClr val="{value}"/></a:{key}>' for key, value in colors.items()
    )
    typeface = '<a:latin typeface="Arial"/><a:ea typeface=""/><a:cs typeface=""/>'
    fill = '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
    lines = "".join(f'<a:ln w="{width}">{fill}</a:ln>' for width in (9525, 25400, 38100))
    effects = "<a:effectStyle><a:effectLst/></a:effectStyle>" * 3
    return (
        f'<a:theme xmlns:a="{_A}" name="Xclaw"><a:themeElements>'
        f'<a:clrScheme name="Xclaw">{scheme}</a:clrScheme>'
        f'<a:fontScheme name="Arial"><a:majorFont>{typeface}</a:majorFont>'
        f"<a:minorFont>{typeface}</a:minorFont></a:fontScheme>"
        f'<a:fmtScheme name="Xclaw"><a:fillStyleLst>{fill * 3}</a:fillStyleLst>'
        f"<a:lnStyleLst>{lines}</a:lnStyleLst><a:effectStyleLst>{effects}</a:effectStyleLst>"
        f"<a:bgFillStyleLst>{fill * 3}</a:bgFillStyleLst></a:fmtScheme>"
        "</a:themeElements></a:theme>"
    )


def _pptx(content: str, title: str) -> bytes:
    slides = _slide_sections(content, title)
    namespaces = f'xmlns:p="{_P}" xmlns:a="{_A}" xmlns:r="{_REL}"'
    mime = f"{_MIME}.presentationml"
    main = "ppt/presentation.xml"
    slide_ids = "".join(
        f'<p:sldId id="{255 + number}" r:id="rId{number}"/>' for number in range(1, len(slides) + 1)
    )
    colors = (
        '<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" '
        'accent2="accent2" accent3="accent3" accent4="accent4" accent5="accent5" '
        'accent6="accent6" hlink="hlink" folHlink="folHlink"/>'
    )
    master_colors = "<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr>"
    parts = {
        main: (
            f"{mime}.presentation.main+xml",
            f"<p:presentation {namespaces}><p:sldMasterIdLst>"
            '<p:sldMasterId id="2147483648" r:id="rIdMaster"/></p:sldMasterIdLst>'
            f"<p:sldIdLst>{slide_ids}</p:sldIdLst>"
            '<p:sldSz cx="12192000" cy="6858000"/><p:notesSz cx="6858000" cy="9144000"/>'
            "</p:presentation>",
        ),
        "ppt/slideMasters/slideMaster1.xml": (
            f"{mime}.slideMaster+xml",
            f"<p:sldMaster {namespaces}><p:cSld>{_shape_tree()}</p:cSld>{colors}"
            '<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/>'
            "</p:sldLayoutIdLst></p:sldMaster>",
        ),
        "ppt/slideLayouts/slideLayout1.xml": (
            f"{mime}.slideLayout+xml",
            f'<p:sldLayout {namespaces} type="blank"><p:cSld name="Blank">'
            f"{_shape_tree()}</p:cSld>{master_colors}</p:sldLayout>",
        ),
        "ppt/theme/theme1.xml": (f"{_MIME}.theme+xml", _slide_theme()),
    }
    links = [("rIdMaster", f"{_REL}/slideMaster", "slideMasters/slideMaster1.xml")]
    relationships = {
        "ppt/slideMasters/_rels/slideMaster1.xml.rels": _relationships(
            ("rId1", f"{_REL}/slideLayout", "../slideLayouts/slideLayout1.xml"),
            ("rId2", f"{_REL}/theme", "../theme/theme1.xml"),
        ),
        "ppt/slideLayouts/_rels/slideLayout1.xml.rels": _relationships(
            ("rId1", f"{_REL}/slideMaster", "../slideMasters/slideMaster1.xml"),
        ),
    }
    for number, (heading, body) in enumerate(slides, 1):
        name = f"slide{number}.xml"
        boxes = _slide_text_box(2, "Title", [heading], y=365760, height=960000, font=3200)
        boxes += _slide_text_box(3, "Body", body, y=1463040, height=4937760, font=2000)
        parts[f"ppt/slides/{name}"] = (
            f"{mime}.slide+xml",
            f"<p:sld {namespaces}><p:cSld>{_shape_tree(boxes)}</p:cSld>{master_colors}</p:sld>",
        )
        links.append((f"rId{number}", f"{_REL}/slide", f"slides/{name}"))
        relationships[f"ppt/slides/_rels/{name}.rels"] = _relationships(
            ("rId1", f"{_REL}/slideLayout", "../slideLayouts/slideLayout1.xml"),
        )
    relationships["ppt/_rels/presentation.xml.rels"] = _relationships(*links)
    return _office_package(main, title, parts, relationships)


_PDF_WIDTH, _PDF_HEIGHT, _PDF_MARGIN = 595, 842, 50
_PDF_BODY_WIDTH = _PDF_WIDTH - 2 * _PDF_MARGIN
_PDF_UNSUPPORTED = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200b-\u200f\ud800-\udfff"
    r"\ufe00-\ufe0f\ufffe\uffff\U00010000-\U0010ffff]"
)
_PDF_RULE = re.compile(r"(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,}")
_PDF_FENCE = re.compile(r"(`{3,}|~{3,})(.*)")
# The first 95 Adobe-GB1 CIDs are the proportional Latin glyphs in STSong-Light.
_PDF_ASCII_WIDTHS = (
    207, 270, 342, 467, 462, 797, 710, 239, 374, 374, 423, 605, 238, 375, 238, 334,
    462, 462, 462, 462, 462, 462, 462, 462, 462, 462, 238, 238, 605, 605, 605, 344,
    748, 684, 560, 695, 739, 563, 511, 729, 793, 318, 312, 666, 526, 896, 758, 772,
    544, 772, 628, 465, 607, 753, 711, 972, 647, 620, 607, 374, 333, 374, 606, 500,
    239, 417, 503, 427, 529, 415, 264, 444, 518, 241, 230, 495, 228, 793, 527, 524,
    524, 504, 338, 336, 277, 517, 450, 652, 466, 452, 407, 370, 258, 370, 605,
)
_PDF_FALLBACK_RUN = re.compile(r"([•¹²³]+)")
_PDF_FALLBACK_WIDTHS = {"•": 350, "¹": 333, "²": 333, "³": 333}


def _pdf_glyph_width(char: str) -> int:
    if " " <= char <= "~":
        return _PDF_ASCII_WIDTHS[ord(char) - 32]
    if char in _PDF_FALLBACK_WIDTHS:
        return _PDF_FALLBACK_WIDTHS[char]
    return 500 if east_asian_width(char) in {"Na", "H"} else 1000


def _pdf_text_width(text: str, size: int) -> float:
    return sum(map(_pdf_glyph_width, text)) * size / 1000


def _pdf_wrap(text: str, width: float, size: int, *, code: bool = False) -> list[str]:
    lines = []
    start = 0
    while start < len(text):
        end = start
        last_space = start
        used = 0.0
        while end < len(text):
            advance = _pdf_glyph_width(text[end]) * size / 1000
            if used + advance > width and end > start:
                break
            used += advance
            end += 1
            if not code and text[end - 1] == " ":
                last_space = end
        if end < len(text) and last_space > start:
            end = last_space
        lines.append(text[start:end] if code else text[start:end].rstrip())
        start = end
        while not code and start < len(text) and text[start] == " ":
            start += 1
    return lines or [""]


def _pdf_text(text: str, size: int, x: float, y: float) -> str:
    commands = [f"BT 1 0 0 1 {x:.2f} {y:.2f} Tm"]
    # Helvetica supplies these marks when the CJK viewer's substitute lacks them.
    for index, run in enumerate(_PDF_FALLBACK_RUN.split(text)):
        if run:
            font, encoding = ("F2", "cp1252") if index % 2 else ("F1", "utf-16-be")
            commands.append(f"/{font} {size} Tf <{run.encode(encoding).hex()}> Tj")
    return " ".join([*commands, "ET"])


class _PDFLayout:
    def __init__(self) -> None:
        self.pages: list[list[str]] = [[]]
        self.y = _PDF_HEIGHT - _PDF_MARGIN

    def _reserve(self, height: int) -> list[str]:
        if self.y - height < _PDF_MARGIN:
            self.pages.append([])
            self.y = _PDF_HEIGHT - _PDF_MARGIN
        return self.pages[-1]

    def paragraph(self, text: str, size: int = 11, *, indent: int = 0, code: bool = False) -> None:
        height = size + 5
        x = _PDF_MARGIN + indent
        width = _PDF_BODY_WIDTH - indent
        for line in _pdf_wrap(text, width, size, code=code):
            page = self._reserve(height)
            if code:
                page.append(
                    f"0.96 g {_PDF_MARGIN} {self.y - height} {_PDF_BODY_WIDTH} {height} re f 0 g"
                )
            if line:
                page.append(_pdf_text(line, size, x, self.y - size))
            self.y -= height

    def rule(self) -> None:
        page = self._reserve(12)
        y = self.y - 4
        page.append(f"0.65 G 0.5 w 50 {y} m 545 {y} l S")
        self.y -= 12

    def table(self, rows: list[list[str]]) -> None:
        width = _PDF_BODY_WIDTH / len(rows[0])
        if width < 18:
            for row in rows:
                self.paragraph(" | ".join(row), size=10)
            return
        for index, row in enumerate(rows):
            columns = [_pdf_wrap(cell, width - 8, 10) for cell in row]
            for offset, cells in enumerate(zip_longest(*columns, fillvalue="")):
                page = self._reserve(16)
                bottom = self.y - 16
                if index == 0:
                    page.append(f"0.94 g 50 {bottom} {_PDF_BODY_WIDTH} 16 re f 0 g")
                for col, cell in enumerate(cells):
                    x = _PDF_MARGIN + width * col
                    page.append(f"0.75 G 0.4 w {x:.2f} {bottom} m {x:.2f} {self.y} l S")
                    if cell:
                        page.append(_pdf_text(cell, 10, x + 4, self.y - 11))
                page.append(f"545 {bottom} m 545 {self.y} l S 50 {bottom} m 545 {bottom} l S")
                if offset == 0 or self.y == _PDF_HEIGHT - _PDF_MARGIN:
                    page.append(f"50 {self.y} m 545 {self.y} l S")
                self.y = bottom

    def markdown(self, content: str) -> None:
        lines = content.splitlines()
        fence = ""
        index = 0
        while index < len(lines):
            line = lines[index].strip()
            marker = _PDF_FENCE.fullmatch(line)
            if fence:
                if marker and marker[1].startswith(fence) and not marker[2]:
                    fence = ""
                else:
                    self.paragraph(lines[index], size=10, indent=8, code=True)
            elif marker:
                fence = marker[1]
            elif not line:
                self.y = max(_PDF_MARGIN, self.y - 7)
            elif _PDF_RULE.fullmatch(line):
                self.rule()
            elif heading := _HEADING.fullmatch(line):
                self.paragraph(heading[2], size=(19, 16, 13)[len(heading[1]) - 1])
            elif bullet := _BULLET.fullmatch(line):
                self.paragraph(f"• {bullet[1]}", indent=12)
            else:
                rows, end = _markdown_table(lines, index)
                if rows:
                    self.table(rows)
                    index = end
                    continue
                self.paragraph(line)
            index += 1


def _pdf_stream(data: bytes) -> bytes:
    body = compress(data)
    header = f"<< /Length {len(body)} /Filter /FlateDecode >>\nstream\n".encode()
    return header + body + b"\nendstream"


def _pdf_unicode_map() -> bytes:
    # Map two-byte character codes (before CID lookup) directly back to Unicode.
    ranges = [
        f"<{high:02X}00> <{high:02X}FF> <{high:02X}00>"
        for high in range(256) if not 0xD8 <= high <= 0xDF
    ]
    cmap = [
        "/CIDInit /ProcSet findresource begin", "12 dict begin", "begincmap",
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
        "/CMapName /Xclaw-UCS def", "/CMapType 2 def",
        "2 begincodespacerange", "<0000> <D7FF>", "<E000> <FFFF>", "endcodespacerange",
    ]
    for start in range(0, len(ranges), 100):
        batch = ranges[start:start + 100]
        cmap.extend([f"{len(batch)} beginbfrange", *batch, "endbfrange"])
    cmap.extend(["endcmap", "CMapName currentdict /CMap defineresource pop", "end", "end"])
    return _pdf_stream("\n".join(cmap).encode())


def _pdf(content: str, title: str) -> bytes:
    # The channels package also imports this exporter.
    from xclaw.channels.math_format import format_math_for_chat

    layout = _PDFLayout()
    if title := " ".join(_PDF_UNSUPPORTED.sub("", title).split()):
        layout.paragraph(title, size=23)
        layout.rule()
    content = _PDF_UNSUPPORTED.sub("", format_math_for_chat(content)).expandtabs(4)
    layout.markdown(content)
    count = len(layout.pages)
    kids = " ".join(f"{number} 0 R" for number in range(8, 8 + 2 * count, 2))
    latin_widths = " ".join(map(str, _PDF_ASCII_WIDTHS))
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Count {count} /Kids [{kids}] >>".encode(),
        b"<< /Type /Font /Subtype /Type0 /BaseFont /STSong-Light"
        b" /Encoding /UniGB-UTF16-H /DescendantFonts [4 0 R] /ToUnicode 6 0 R >>",
        b"<< /Type /Font /Subtype /CIDFontType0 /BaseFont /STSong-Light"
        b" /CIDSystemInfo << /Registry (Adobe) /Ordering (GB1) /Supplement 4 >>"
        + f" /FontDescriptor 5 0 R /DW 1000 /W [1 [{latin_widths}]] >>".encode(),
        b"<< /Type /FontDescriptor /FontName /STSong-Light /Flags 6"
        b" /FontBBox [-25 -254 1000 880] /ItalicAngle 0 /Ascent 880 /Descent -120"
        b" /CapHeight 880 /StemV 80 >>",
        _pdf_unicode_map(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    for number, page in enumerate(layout.pages, 1):
        footer = f"{number} / {count}"
        x = (_PDF_WIDTH - _pdf_text_width(footer, 9)) / 2
        page.append(_pdf_text(footer, 9, x, 30))
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {_PDF_WIDTH} {_PDF_HEIGHT}]"
            f" /Resources << /Font << /F1 3 0 R /F2 7 0 R >> >>"
            f" /Contents {len(objects) + 2} 0 R >>"
            .encode()
        )
        objects.append(_pdf_stream("\n".join(page).encode()))

    output = BytesIO()
    output.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(output.tell())
        output.write(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = output.tell()
    output.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        output.write(f"{offset:010d} 00000 n \n".encode())
    output.write(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    if output.tell() > MAX_ARTIFACT_BYTES:
        raise ValueError(f"Generated artifact exceeds the {MAX_ARTIFACT_BYTES:,}-byte size limit")
    return output.getvalue()


def build_export_bytes(content: str, fmt: str, *, title: str = "") -> bytes:
    extension = _extension(fmt)
    if extension == ".md":
        if title and not content.lstrip().startswith("#"):
            content = f"# {title}\n\n{content}"
        return content.encode("utf-8")
    if extension == ".txt":
        return content.encode("utf-8")
    if extension == ".json":
        try:
            formatted = json.dumps(
                json.loads(content), ensure_ascii=False, indent=2, allow_nan=False
            )
        except (ValueError, RecursionError):
            formatted = json.dumps(
                {"title": title, "content": content}, ensure_ascii=False, indent=2
            )
        return formatted.encode("utf-8", errors="backslashreplace")
    if extension == ".docx":
        return _docx(content, title)
    if extension == ".pptx":
        return _pptx(content, title)
    if extension == ".pdf":
        return _pdf(content, title)

    content = content.removeprefix("\ufeff")
    lines = content.strip().splitlines()
    rows, end = _markdown_table(lines, 0)
    if not rows or end != len(lines):
        rows = []
    if extension == ".xlsx":
        return _xlsx(rows or list(csv.reader(StringIO(content, newline=""))), title)
    if rows:
        output = StringIO(newline="")
        csv.writer(output).writerows(rows)
        content = output.getvalue()
    return content.encode("utf-8-sig")


def save_generated_artifact(
    data_dir: Path,
    filename: str,
    data: bytes,
    *,
    max_files: int = 50,
    max_bytes: int = MAX_ARTIFACT_BYTES,
    max_age_days: int | None = None,
    max_total_bytes: int | None = None,
    protected_names: Collection[str] = (),
) -> Path:
    if len(data) > max_bytes:
        raise ValueError(f"Generated artifact exceeds the {max_bytes:,}-byte size limit")
    if max_files < 1:
        raise ValueError("max_files must be at least 1")
    if (
        not filename
        or filename.startswith(".")
        or filename.endswith((" ", "."))
        or any(char in '/\\<>:"|?*' or category(char) in {"Cc", "Cf", "Cs"} for char in filename)
        or _RESERVED_NAME.match(filename)
        or len(filename.encode("utf-8")) > 246
    ):
        raise ValueError("Invalid generated artifact filename")

    directory = data_dir / "generated"
    path = directory / filename
    with _ARTIFACT_LOCK:
        directory.mkdir(parents=True, exist_ok=True)
        if not S_ISDIR(directory.lstat().st_mode):
            raise OSError("Generated artifact directory is not a regular directory")
        with NamedTemporaryFile(dir=data_dir) as temporary:
            temporary.write(data)
            temporary.flush()
            try:
                os.link(temporary.name, path)
            except FileExistsError:
                path = path.with_stem(f"{path.stem}-{uuid4().hex[:8]}")
                os.link(temporary.name, path)
        cleanup_generated_artifacts(
            data_dir, max_files=max_files, max_age_days=max_age_days,
            max_total_bytes=max_total_bytes, protected_names={*protected_names, path.name},
        )
    return path


def cleanup_generated_artifacts(
    data_dir: Path,
    *,
    max_age_days: int | None = 14,
    max_files: int = 50,
    max_total_bytes: int | None = 100 * 1024 * 1024,
    protected_names: Collection[str] = (),
    now: float | None = None,
) -> int:
    """Prune by age, then retain the newest files that fit alongside protected files."""
    directory = data_dir / "generated"
    protected = set(protected_names)
    with _ARTIFACT_LOCK:
        try:
            if not S_ISDIR(directory.lstat().st_mode):
                return 0
        except FileNotFoundError:
            return 0

        cutoff = None if max_age_days is None else (
            (time() if now is None else now) - max_age_days * 86400
        )
        kept_count = kept_bytes = deleted = 0
        files = []
        for candidate in directory.iterdir():
            try:
                info = candidate.lstat()
            except FileNotFoundError:
                continue
            if not S_ISREG(info.st_mode):
                continue
            if candidate.name in protected:
                kept_count += 1
                kept_bytes += info.st_size
            elif cutoff is not None and info.st_mtime < cutoff:
                try:
                    candidate.unlink()
                except FileNotFoundError:
                    continue
                deleted += 1
            else:
                files.append((info.st_mtime_ns, candidate, info.st_size))

        over_budget = False
        for _, candidate, size in sorted(files, reverse=True):
            over_budget = (
                over_budget or kept_count >= max_files
                or (max_total_bytes is not None and kept_bytes + size > max_total_bytes)
            )
            if over_budget:
                try:
                    candidate.unlink()
                except FileNotFoundError:
                    continue
                deleted += 1
            else:
                kept_count += 1
                kept_bytes += size
        return deleted


def _retention_limits(settings: Settings) -> dict[str, int]:
    return {
        "max_age_days": settings.generated_artifact_max_age_days,
        "max_files": settings.generated_artifact_max_files,
        "max_total_bytes": settings.generated_artifact_max_total_mb * 1024 * 1024,
    }


def cleanup_chat_artifacts(settings: Settings, db: Database, *, now: float) -> int:
    with _ARTIFACT_LOCK:
        return cleanup_generated_artifacts(
            settings.data_dir, **_retention_limits(settings), now=now,
            protected_names=db.list_app_setting_values_by_prefix(LATEST_IMAGE_PREFIX),
        )


def save_chat_artifact(
    settings: Settings,
    db: Database | None,
    filename: str,
    data: bytes,
    *,
    max_bytes: int = MAX_ARTIFACT_BYTES,
    latest_image_chat_id: str = "",
    existing_path: Path | None = None,
) -> Path:
    with _ARTIFACT_LOCK:
        path = existing_path
        # An in-flight delivery can outlive its saved copy when another chat is pruning.
        if path is None or path.is_symlink() or not path.is_file() or path.read_bytes() != data:
            path = save_generated_artifact(
                settings.data_dir, filename, data, max_bytes=max_bytes,
                **_retention_limits(settings),
                protected_names=db.list_app_setting_values_by_prefix(LATEST_IMAGE_PREFIX)
                if db is not None else (),
            )
        if db is not None and latest_image_chat_id:
            db.set_app_setting(f"{LATEST_IMAGE_PREFIX}{latest_image_chat_id}", path.name)
        return path

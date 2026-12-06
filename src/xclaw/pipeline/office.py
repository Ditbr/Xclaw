"""Bounded text and raster extraction from Office Open XML packages."""

from __future__ import annotations

import posixpath
import re
import xml.etree.ElementTree as ET
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from io import BytesIO
from urllib.parse import unquote, urlsplit
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo

from xclaw.pipeline.errors import IngestError

OFFICE_ATTACHMENT_SUFFIXES = (".docx", ".pptx", ".xlsx")
LEGACY_OFFICE_SUFFIXES = (".doc", ".ppt", ".xls")
MAX_OFFICE_BYTES = 10 * 1024 * 1024
LEGACY_OFFICE_MESSAGE = (
    "暂不支持旧版二进制 Office 格式（.doc/.ppt/.xls），请另存为"
    " .docx/.pptx/.xlsx 或导出为 PDF 后再发送。"
)
MAX_OFFICE_CHARS = 12_000

_MAX_XML_BYTES = 20 * 1024 * 1024
_MAX_MEDIA_BYTES = 5 * 1024 * 1024
_MAX_TOTAL_MEDIA_BYTES = 25 * 1024 * 1024
_MAX_IMAGE_PIXELS = 25_000_000
_RASTER_FORMATS = ("PNG", "JPEG", "WEBP", "GIF", "BMP", "TIFF", "ICO")
_CORRUPT = "无法读取该 Office 文档，请确认文件未损坏。"
_TOO_LARGE = "Office 文档解压后体积过大，超出安全限制。"
_OLE2_HEADER = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


class NoOfficeTextError(IngestError):
    def __init__(self, title: str) -> None:
        super().__init__("Office 文档未检测到可提取文字或内嵌图片，暂无法解析。")
        self.title = title


def validate_office_size(data: bytes) -> None:
    if len(data) > MAX_OFFICE_BYTES:
        raise IngestError("Office 文档超过 10 MiB 大小限制。")


class _OfficeTreeBuilder(ET.TreeBuilder):
    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        # OOXML does not need DTDs. Reject them before parsing any entity references.
        raise IngestError(_CORRUPT)


@contextmanager
def _office_archive(data: bytes) -> Iterator[ZipFile]:
    validate_office_size(data)
    if data.startswith(_OLE2_HEADER):
        raise IngestError("暂不支持加密或受密码保护的 Office 文档。")
    try:
        with ZipFile(BytesIO(data)) as archive:
            yield archive
    except IngestError:
        raise
    except (BadZipFile, EOFError, OSError, RuntimeError, ValueError, zlib.error) as error:
        raise IngestError(_CORRUPT) from error


def _read_member(archive: ZipFile, member: ZipInfo, limit: int) -> bytes:
    # Restrict codecs to those used by OOXML and bounded by ZipExtFile.read().
    if member.compress_type not in (ZIP_STORED, ZIP_DEFLATED):
        raise IngestError(_CORRUPT)
    with archive.open(member) as stream:
        return stream.read(limit + 1)


class _OfficeParts:
    def __init__(self, archive: ZipFile) -> None:
        self.archive = archive
        self.members = {member.filename: member for member in archive.infolist()}
        self.xml_remaining = _MAX_XML_BYTES

    def xml(self, path: str, *, required: bool = False) -> ET.Element | None:
        member = self.members.get(path)
        if member is None:
            if required:
                raise IngestError(_CORRUPT)
            return None
        data = _read_member(self.archive, member, self.xml_remaining)
        if len(data) > self.xml_remaining:
            raise IngestError(_TOO_LARGE)
        self.xml_remaining -= len(data)
        try:
            return ET.fromstring(data, parser=ET.XMLParser(target=_OfficeTreeBuilder()))
        except (ET.ParseError, LookupError) as error:
            raise IngestError(_CORRUPT) from error

    def relationships(self, part: str, kind: str) -> dict[str, str]:
        directory, basename = posixpath.split(part)
        root = self.xml(posixpath.join(directory, "_rels", basename + ".rels"))
        if root is None:
            return {}
        targets = {}
        for relation in root.findall("{*}Relationship"):
            target = relation.get("Target", "")
            relation_id = relation.get("Id")
            if not target or not relation_id or relation.get("TargetMode") == "External":
                continue
            if not relation.get("Type", "").endswith("/" + kind):
                continue
            uri = urlsplit(target)
            if uri.scheme or uri.netloc or uri.query or uri.fragment:
                continue
            path = unquote(uri.path)
            if path.startswith("/"):
                path = posixpath.normpath(path.lstrip("/"))
            else:
                path = posixpath.normpath(posixpath.join(directory, path))
            if path in self.members:
                targets[relation_id] = path
        return targets

    def numbered_parts(self, pattern: str) -> list[tuple[str, str]]:
        matches = [
            (match[1], name)
            for name in self.members
            if (match := re.fullmatch(pattern, name, re.ASCII))
        ]
        return sorted(matches, key=lambda pair: (len(pair[0].lstrip("0")), pair[0].lstrip("0")))


def _local_name(node: ET.Element) -> str:
    return node.tag.rsplit("}", 1)[-1]


def _relationship_id(node: ET.Element) -> str:
    return next((value for name, value in node.attrib.items() if name.endswith("}id")), "")


def _markdown_table(rows: list[list[str]], *, max_chars: int) -> str:
    width = max((len(row) for row in rows), default=0)
    if not width or not any(cell.strip() for row in rows for cell in row):
        return ""
    # Padding a ragged table to its widest row can multiply the size of the XML input.
    max_chars = max(1, max_chars)
    width = min(width, max(1, (max_chars - 1) // len("| --- ")))

    def line(row: list[str]) -> str:
        cells = [
            " ".join(cell[:max_chars].split()).replace("\\", "\\\\").replace("|", "\\|")
            for cell in row[:width]
        ]
        return "| " + " | ".join(cells + [""] * (width - len(cells))) + " |"

    lines = [line(rows[0]), line(["---"] * width)]
    length = sum(len(text) + 1 for text in lines) - 1
    for row in rows[1:]:
        text = line(row)
        length += len(text) + 1
        if length > max_chars:
            break
        lines.append(text)
    return "\n".join(lines)


def _word_paragraph(paragraph: ET.Element) -> str:
    pieces = []
    for node in paragraph.iter():
        name = _local_name(node)
        if name == "t":
            pieces.append(node.text or "")
        elif name == "tab":
            pieces.append("\t")
        elif name in ("br", "cr"):
            pieces.append("\n")
    return "".join(pieces).strip()


def _word_blocks(body: ET.Element, max_chars: int) -> Iterator[str]:
    for element in body:
        name = _local_name(element)
        if name == "p":
            text = _word_paragraph(element)
            if not text:
                continue
            style = element.find("{*}pPr/{*}pStyle")
            if style is not None:
                value = next(
                    (
                        value for key, value in style.attrib.items()
                        if key.rsplit("}", 1)[-1] == "val"
                    ),
                    "",
                ).strip()
                heading = re.fullmatch(r"(?:Heading|标题)\s*([1-6])", value, re.IGNORECASE)
                if value.casefold() == "title":
                    text = "# " + text
                elif heading:
                    text = "#" * int(heading[1]) + " " + text
            yield text
        elif name == "tbl":
            rows = [
                [
                    "\n".join(_word_paragraph(p) for p in cell.iterfind(".//{*}p"))
                    for cell in row.findall("{*}tc")
                ]
                for row in element.findall("{*}tr")
            ]
            if table := _markdown_table(rows, max_chars=max_chars):
                yield table


def _word_text(parts: _OfficeParts, max_chars: int) -> Iterator[str]:
    document = parts.xml("word/document.xml", required=True)
    body = document.find("{*}body")
    if body is None:
        raise IngestError(_CORRUPT)
    yield from _word_blocks(body, max_chars)
    footnotes = parts.xml("word/footnotes.xml")
    if footnotes is not None:
        notes = [
            text
            for note in footnotes.findall("{*}footnote")
            for text in _word_blocks(note, max_chars)
        ]
        if notes:
            yield "## 脚注\n\n" + "\n\n".join(notes)


def _drawing_paragraph(paragraph: ET.Element) -> str:
    return "".join(
        "\n" if _local_name(node) == "br" else (node.text or "")
        for node in paragraph.iter()
        if _local_name(node) in ("br", "t")
    ).strip()


def _drawing_blocks(root: ET.Element, max_chars: int, *, notes: bool = False) -> Iterator[str]:
    pending = [iter(root)]
    while pending:
        element = next(pending[-1], None)
        if element is None:
            pending.pop()
            continue
        name = _local_name(element)
        if name == "p":
            if text := _drawing_paragraph(element):
                yield text
        elif name == "tbl":
            rows = [
                [
                    "\n".join(_drawing_paragraph(p) for p in cell.iterfind("{*}txBody/{*}p"))
                    for cell in row.findall("{*}tc")
                ]
                for row in element.findall("{*}tr")
            ]
            if table := _markdown_table(rows, max_chars=max_chars):
                yield table
        else:
            if notes and name == "sp":
                placeholder = element.find("{*}nvSpPr/{*}nvPr/{*}ph")
                if placeholder is not None and placeholder.get("type") in {
                    "hdr", "ftr", "dt", "sldNum", "sldImg",
                }:
                    continue
            pending.append(iter(element))


def _slide_text(parts: _OfficeParts, max_slides: int, max_chars: int) -> Iterator[str]:
    presentation = parts.xml("ppt/presentation.xml")
    paths = []
    if presentation is not None:
        targets = parts.relationships("ppt/presentation.xml", "slide")
        paths = [
            targets[relation_id]
            for node in presentation.iterfind("{*}sldIdLst/{*}sldId")
            if (relation_id := _relationship_id(node)) in targets
        ]
    if not paths:
        paths = [path for _, path in parts.numbered_parts(r"ppt/slides/slide(\d+)\.xml")]

    for number, path in enumerate(paths[:max_slides], 1):
        blocks = list(_drawing_blocks(parts.xml(path, required=True), max_chars))
        notes_paths = parts.relationships(path, "notesSlide")
        if notes_paths:
            notes_root = parts.xml(next(iter(notes_paths.values())), required=True)
            notes = "\n\n".join(_drawing_blocks(notes_root, max_chars, notes=True))
            if notes:
                lines = notes.splitlines()
                quoted = [f"> 演讲者备注：{lines[0]}", *(f"> {line}" for line in lines[1:])]
                blocks.append("\n".join(quoted))
        if blocks:
            yield f"## 第 {number} 页\n\n" + "\n\n".join(blocks)


def _rich_text(element: ET.Element) -> str:
    return "".join(
        node.text or ""
        for node in element.findall("{*}t") + element.findall("{*}r/{*}t")
    )


def _cell_value(cell: ET.Element, strings: list[str]) -> str:
    kind = cell.get("t")
    if kind == "inlineStr":
        inline = cell.find("{*}is")
        return _rich_text(inline).strip() if inline is not None else ""
    value = cell.findtext("{*}v", "").strip()
    if kind == "s":
        try:
            index = int(value)
        except ValueError:
            return ""
        return strings[index] if 0 <= index < len(strings) else ""
    if kind == "b":
        return {"0": "FALSE", "1": "TRUE"}.get(value, value)
    return value


def _sheet_row(row: ET.Element, strings: list[str], max_cols: int) -> list[str]:
    values = [""] * max_cols
    column = 0
    for cell in row.iterfind("{*}c"):
        if match := re.fullmatch(r"([A-Z]+)[0-9]+", cell.get("r", ""), re.IGNORECASE | re.ASCII):
            column = 0
            for char in match[1].upper():
                column = column * 26 + ord(char) - ord("A") + 1
                if column > max_cols:
                    break
            column -= 1
        if column < max_cols:
            values[column] = _cell_value(cell, strings)
        column += 1
    while values and not values[-1]:
        values.pop()
    return values


def _sheet_text(
    parts: _OfficeParts, max_sheets: int, max_rows: int, max_cols: int, max_chars: int,
) -> tuple[list[str], str]:
    workbook = parts.xml("xl/workbook.xml")
    sheets = []
    if workbook is not None:
        targets = parts.relationships("xl/workbook.xml", "worksheet")
        sheets = [
            (node.get("name") or f"Sheet{number}", targets[relation_id])
            for number, node in enumerate(workbook.iterfind("{*}sheets/{*}sheet"), 1)
            if (relation_id := _relationship_id(node)) in targets
        ]
    if not sheets:
        sheets = [
            (f"Sheet{number}", path)
            for number, path in parts.numbered_parts(r"xl/worksheets/sheet(\d+)\.xml")
        ]
    strings = []
    shared = parts.xml("xl/sharedStrings.xml")
    if shared is not None:
        strings = [_rich_text(item).strip() for item in shared.iterfind("{*}si")]

    blocks = []
    truncated_rows = False
    for name, path in sheets[:max_sheets]:
        worksheet = parts.xml(path, required=True)
        rows = []
        for index, row in enumerate(worksheet.iterfind("{*}sheetData/{*}row")):
            if index >= max_rows:
                truncated_rows = True
                break
            if values := _sheet_row(row, strings, max_cols):
                rows.append(values)
        if table := _markdown_table(rows, max_chars=max_chars):
            blocks.append(f"## 工作表：{' '.join(name.split())}\n\n{table}")

    limits = []
    if len(sheets) > max_sheets:
        limits.append(f"前 {max_sheets} 张工作表")
    if truncated_rows:
        limits.append(f"每张表前 {max_rows} 行")
    notice = "（内容已截断，仅显示" + "、".join(limits) + "。）" if limits else ""
    return blocks, notice


def truncate_office_text(text: str, max_chars: int = MAX_OFFICE_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    prefix = text[:max(0, max_chars)].rstrip()
    # Keep complete lines when a cutoff would leave an incomplete Markdown table row.
    if prefix and text[len(prefix):len(prefix) + 1] != "\n":
        head, separator, line = prefix.rpartition("\n")
        if separator and line.startswith("|"):
            if text.startswith("| --- ", len(head) + 1):
                # A clipped divider would leave a header that Markdown cannot render as a table.
                return head.rpartition("\n")[0].rstrip() or head.strip("| ").strip()
            return head.rstrip()
        if separator and len(head) >= max_chars * 0.8:
            return head.rstrip()
    return prefix


def extract_office_text(
    data: bytes, suffix: str, *, max_chars: int = MAX_OFFICE_CHARS,
    max_slides: int = 60, max_sheets: int = 20, max_rows: int = 200, max_cols: int = 30,
) -> tuple[str, str]:
    """Return the metadata title and Markdown content for an OOXML attachment."""
    suffix = suffix.lower()
    if suffix not in OFFICE_ATTACHMENT_SUFFIXES:
        raise IngestError("Office 附件须为 .docx、.pptx 或 .xlsx 格式。")
    with _office_archive(data) as archive:
        parts = _OfficeParts(archive)
        core = parts.xml("docProps/core.xml")
        title_node = (
            core.find("{http://purl.org/dc/elements/1.1/}title") if core is not None else None
        )
        title = (
            " ".join("".join(title_node.itertext()).split())[:MAX_OFFICE_CHARS].rstrip()
            if title_node is not None else ""
        )
        notice = ""
        if suffix == ".docx":
            blocks = list(_word_text(parts, max_chars))
        elif suffix == ".pptx":
            blocks = list(_slide_text(parts, max_slides, max_chars))
        else:
            blocks, notice = _sheet_text(parts, max_sheets, max_rows, max_cols, max_chars)
        if not blocks:
            raise NoOfficeTextError(title)
        content = "\n\n".join(blocks)
        if notice and len(notice) + 2 < max_chars:
            content = truncate_office_text(content, max_chars - len(notice) - 2)
            return title, f"{content}\n\n{notice}"
        return title, truncate_office_text(content, max_chars)


def _office_jpeg(raw: bytes, min_edge: int) -> tuple[int, bytes] | None:
    from PIL import Image, ImageOps

    try:
        with Image.open(BytesIO(raw), formats=_RASTER_FORMATS) as source:
            width, height = source.size
            area = width * height
            if min(width, height) < min_edge or area > _MAX_IMAGE_PIXELS:
                return None
            image = ImageOps.exif_transpose(source)
            image.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
            if image.has_transparency_data:
                rgba = image.convert("RGBA")
                image = Image.new("RGB", rgba.size, "white")
                image.paste(rgba, mask=rgba.getchannel("A"))
            else:
                image = image.convert("RGB")
            output = BytesIO()
            image.save(output, format="JPEG", quality=90)
            return area, output.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None


def extract_office_images(
    data: bytes, suffix: str, *, max_images: int = 5, min_edge: int = 64,
) -> list[tuple[int, bytes]]:
    """Return (original pixel area, JPEG bytes) for the largest embedded raster images."""
    prefix = {".docx": "word/media/", ".pptx": "ppt/media/"}.get(suffix.lower())
    if prefix is None or max_images <= 0:
        return []
    remaining = _MAX_TOTAL_MEDIA_BYTES
    images = []
    with _office_archive(data) as archive:
        for member in archive.infolist():
            if member.is_dir() or not member.filename.startswith(prefix):
                continue
            limit = min(remaining, _MAX_MEDIA_BYTES)
            raw = _read_member(archive, member, limit)
            remaining -= len(raw)
            if len(raw) <= limit and (image := _office_jpeg(raw, min_edge)) is not None:
                images.append(image)
                images.sort(key=lambda item: item[0], reverse=True)
                del images[max_images:]
            if remaining <= 0:
                break
    return images

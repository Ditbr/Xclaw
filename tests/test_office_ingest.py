"""Offline OOXML parsing, safety limits, and publishing coverage."""

from hashlib import sha256
from io import BytesIO
from unittest.mock import AsyncMock
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from PIL import Image
from test_ingest_web import SynthesisRouter
from test_pipeline import ExampleEmbedding

from xclaw.config import Settings
from xclaw.pipeline import ingest, office
from xclaw.pipeline.ingest import IngestError
from xclaw.storage.db import Database

OOXML = "http://schemas.openxmlformats.org"
OFFICE_REL = f"{OOXML}/officeDocument/2006/relationships"
PACKAGE_REL = f"{OOXML}/package/2006/relationships"
WORD_NS = f"{OOXML}/wordprocessingml/2006/main"
PPT_NS = f"{OOXML}/presentationml/2006/main"
DRAW_NS = f"{OOXML}/drawingml/2006/main"
SHEET_NS = f"{OOXML}/spreadsheetml/2006/main"
CORE = f"""<cp:coreProperties xmlns:cp="{OOXML}/package/2006/metadata/core-properties"
  xmlns:dc="http://purl.org/dc/elements/1.1/">
  <dc:title>  归档 &amp; 检查点  </dc:title>
</cp:coreProperties>"""


def archive(parts):
    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as package:
        for path, value in parts.items():
            package.writestr(path, value)
    return output.getvalue()


def relationships(*entries):
    links = "".join(
        f'<Relationship Id="{rid}" Type="{OFFICE_REL}/{kind}" Target="{target}"/>'
        for rid, kind, target in entries
    )
    return f'<Relationships xmlns="{PACKAGE_REL}">{links}</Relationships>'


def word_xml(body=""):
    return f'<w:document xmlns:w="{WORD_NS}"><w:body>{body}</w:body></w:document>'


def word_paragraph(text, style=""):
    properties = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    return f"<w:p>{properties}<w:r><w:t>{text}</w:t></w:r></w:p>"


def make_docx():
    body = (
        word_paragraph("总览", "Title")
        + word_paragraph("运行手册", "Heading2")
        + word_paragraph("检查点", "标题 6")
        + "<w:p><w:r><w:t>中文</w:t><w:tab/><w:t>段落</w:t><w:br/>"
        "<w:t>第二行</w:t><w:cr/><w:t>第三行</w:t></w:r></w:p>"
        "<w:tbl><w:tr><w:tc>" + word_paragraph("名称") + "</w:tc><w:tc>"
        + word_paragraph("说明") + "</w:tc></w:tr><w:tr><w:tc>"
        + word_paragraph("A|B") + "</w:tc><w:tc>"
        + word_paragraph("第一项") + word_paragraph("第二项") + "</w:tc></w:tr></w:tbl>"
        + word_paragraph("表格之后")
    )
    notes = (
        f'<w:footnotes xmlns:w="{WORD_NS}"><w:footnote w:id="-1"><w:p/></w:footnote>'
        '<w:footnote w:id="1">' + word_paragraph("脚注正文") + "</w:footnote></w:footnotes>"
    )
    return archive({
        "_rels/.rels": relationships(("rId1", "officeDocument", "word/document.xml")),
        "docProps/core.xml": CORE,
        "word/document.xml": word_xml(body),
        "word/_rels/document.xml.rels": relationships(("rId1", "footnotes", "footnotes.xml")),
        "word/footnotes.xml": notes,
    })


def slide_xml(body=""):
    return f'<p:sld xmlns:p="{PPT_NS}" xmlns:a="{DRAW_NS}"><p:cSld>{body}</p:cSld></p:sld>'


def drawing_paragraph(text):
    return f"<a:p><a:r><a:t>{text}</a:t></a:r></a:p>"


def worksheet(rows=""):
    return f'<worksheet xmlns="{SHEET_NS}"><sheetData>{rows}</sheetData></worksheet>'


def test_docx_order_title_headings_table_and_footnotes():
    title, content = office.extract_office_text(make_docx(), ".DOCX")
    assert title == "归档 & 检查点"
    assert content == (
        "# 总览\n\n## 运行手册\n\n###### 检查点\n\n中文\t段落\n第二行\n第三行\n\n"
        "| 名称 | 说明 |\n| --- | --- |\n| A\\|B | 第一项 第二项 |\n\n"
        "表格之后\n\n## 脚注\n\n脚注正文"
    )
    _, clipped = office.extract_office_text(make_docx(), ".docx", max_chars=13)
    assert clipped == "# 总览\n\n## 运行手册"


def test_docx_ragged_table_keeps_a_readable_prefix_within_character_budget():
    cell = "<w:tc>" + word_paragraph("A") + "</w:tc>"
    table = "<w:tbl><w:tr>" + cell * 150 + "</w:tr>"
    table += ("<w:tr>" + cell + "</w:tr>") * 150 + "</w:tbl>"
    data = archive({"word/document.xml": word_xml(table)})
    _, content = office.extract_office_text(data, ".docx", max_chars=100)
    assert "A" in content and len(content) <= 100


def test_pptx_relationship_order_tables_and_speaker_notes():
    presentation = f"""<p:presentation xmlns:p="{PPT_NS}" xmlns:r="{OFFICE_REL}">
      <p:sldIdLst><p:sldId id="258" r:id="rId8"/><p:sldId id="256" r:id="rId2"/></p:sldIdLst>
    </p:presentation>"""
    table = "<a:tbl><a:tr><a:tc><a:txBody>" + drawing_paragraph("列|头")
    table += "</a:txBody></a:tc></a:tr></a:tbl>"
    second_slide = (
        "<p:spTree><p:sp><p:txBody>" + drawing_paragraph("先读这一页")
        + "</p:txBody></p:sp><p:graphicFrame><a:graphic><a:graphicData>" + table
        + "</a:graphicData></a:graphic></p:graphicFrame></p:spTree>"
    )
    notes = f"""<p:notes xmlns:p="{PPT_NS}" xmlns:a="{DRAW_NS}"><p:cSld><p:spTree>
      <p:sp><p:nvSpPr><p:nvPr><p:ph type="sldNum"/></p:nvPr></p:nvSpPr>
        <p:txBody>{drawing_paragraph("999")}</p:txBody></p:sp>
      <p:sp><p:nvSpPr><p:nvPr><p:ph type="body"/></p:nvPr></p:nvSpPr>
        <p:txBody>{drawing_paragraph("备注一")}{drawing_paragraph("备注二")}</p:txBody></p:sp>
    </p:spTree></p:cSld></p:notes>"""
    data = archive({
        "docProps/core.xml": CORE,
        "ppt/presentation.xml": presentation,
        "ppt/_rels/presentation.xml.rels": relationships(
            ("rId2", "slide", "slides/slide2.xml"),
            ("rId8", "slide", "/ppt/slides/slide10.xml"),
        ),
        "ppt/slides/slide2.xml": slide_xml(drawing_paragraph("后读这一页")),
        "ppt/slides/slide10.xml": slide_xml(second_slide),
        "ppt/slides/_rels/slide10.xml.rels": relationships(
            ("rId1", "notesSlide", "../notesSlides/notesSlide4.xml"),
        ),
        "ppt/notesSlides/notesSlide4.xml": notes,
    })
    title, content = office.extract_office_text(data, ".pptx")
    assert title == "归档 & 检查点"
    assert content == (
        "## 第 1 页\n\n先读这一页\n\n| 列\\|头 |\n| --- |\n\n"
        "> 演讲者备注：备注一\n> \n> 备注二\n\n## 第 2 页\n\n后读这一页"
    )
    assert "第 2 页" not in office.extract_office_text(data, ".pptx", max_slides=1)[1]


def test_pptx_numeric_fallback_keeps_original_position_of_nonempty_slides():
    data = archive({
        "ppt/slides/slide10.xml": slide_xml(drawing_paragraph("最后")),
        "ppt/slides/slide2.xml": slide_xml(drawing_paragraph("最先")),
        "ppt/slides/slide5.xml": slide_xml(),
    })
    assert office.extract_office_text(data, ".pptx") == (
        "", "## 第 1 页\n\n最先\n\n## 第 3 页\n\n最后",
    )


def test_xlsx_workbook_order_rich_text_sparse_cells_and_truncation():
    workbook = f"""<workbook xmlns="{SHEET_NS}" xmlns:r="{OFFICE_REL}"><sheets>
        <sheet name="销售" sheetId="2" r:id="rId2"/>
        <sheet name="数据" sheetId="1" r:id="rId1"/>
      </sheets></workbook>"""
    first_rows = """
      <row r="1"><c r="A1" t="s"><v>0</v></c><c r="C1" t="inlineStr">
        <is><r><t>内联</t></r><r><t>表头</t></r></is></c></row>
      <row r="2"><c r="A2"/></row>
      <row r="3"><c r="A3"><f>40+2</f><v>42</v></c><c r="B3" t="b"><v>1</v></c>
        <c r="C3" t="b"><v>0</v></c><c r="D3"/><c r="AE3"><v>9999</v></c></row>
      <row r="4"><c r="A4" t="e"><v>#DIV/0!</v></c><c r="B4" t="str"><v>cached</v></c>
        <c r="C4" t="inlineStr"><is><t>plain</t></is></c></row>
      <row r="5"><c r="C5" t="s"><v>-1</v></c><c r="D5" t="s"><v>9999</v></c></row>
    """
    data = archive({
        "docProps/core.xml": CORE,
        "xl/workbook.xml": workbook,
        "xl/_rels/workbook.xml.rels": relationships(
            ("rId1", "worksheet", "worksheets/sheet1.xml"),
            ("rId2", "worksheet", "worksheets/sheet2.xml"),
        ),
        "xl/sharedStrings.xml": f"""<sst xmlns="{SHEET_NS}">
          <si><r><t>富</t></r><r><t>文本</t></r><rPh><t>phonetic</t></rPh></si>
          <si><t>普通值</t></si></sst>""",
        "xl/worksheets/sheet1.xml": worksheet('<row><c t="s"><v>1</v></c></row>'),
        "xl/worksheets/sheet2.xml": worksheet(first_rows),
    })
    title, content = office.extract_office_text(data, ".xlsx")
    assert title == "归档 & 检查点"
    assert content == (
        "## 工作表：销售\n\n| 富文本 |  | 内联表头 |\n| --- | --- | --- |\n"
        "| 42 | TRUE | FALSE |\n| #DIV/0! | cached | plain |\n\n"
        "## 工作表：数据\n\n| 普通值 |\n| --- |"
    )
    _, capped = office.extract_office_text(data, ".xlsx", max_sheets=1, max_rows=3, max_cols=2)
    assert "| 富文本 |  |\n| --- | --- |\n| 42 | TRUE |" in capped
    assert "（内容已截断，仅显示前 1 张工作表、每张表前 3 行。）" in capped
    assert all(value not in capped for value in ("#DIV/0!", "数据", "内联表头"))


def test_xlsx_numeric_fallback_default_row_cap_and_character_limit():
    rows = "".join(
        f'<row r="{number}"><c r="A{number}"><v>{number}</v></c></row>'
        for number in range(1, 202)
    )
    data = archive({
        "xl/worksheets/sheet10.xml": worksheet('<row><c><v>later</v></c></row>'),
        "xl/worksheets/sheet2.xml": worksheet(rows),
    })
    _, content = office.extract_office_text(data, ".xlsx")
    assert content.index("## 工作表：Sheet2") < content.index("## 工作表：Sheet10")
    assert "| 200 |" in content and "| 201 |" not in content
    assert "每张表前 200 行" in content
    _, clipped = office.extract_office_text(data, ".xlsx", max_chars=100)
    assert len(clipped) <= 100 and "每张表前 200 行" in clipped


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"OLE2", "暂不支持加密或受密码保护"),
        (b"PK\x03\x04broken", "无法读取该 Office 文档"),
        (archive({"word/document.xml": "<w:document/>"}), "无法读取该 Office 文档"),
        (
            archive({"word/document.xml": '<!DOCTYPE x [<!ENTITY a "A">]><x>&a;</x>'}),
            "无法读取该 Office 文档",
        ),
    ],
)
def test_office_rejects_encrypted_or_corrupt_input(data, message):
    with pytest.raises(IngestError, match=message):
        office.extract_office_text(data, ".docx")


def test_office_size_and_decompression_limits():
    with pytest.raises(IngestError, match="超过 10 MiB"):
        office.extract_office_text(b"0" * (office.MAX_OFFICE_BYTES + 1), ".docx")
    half = " " * (10 * 1024 * 1024)
    # Each XML part fits on its own. Together they exceed the remaining budget.
    combined = archive({"docProps/core.xml": "<core>" + half + "</core>",
                        "word/document.xml": word_xml(half)})
    for data in (combined, archive({"word/document.xml": word_xml(half * 3)})):
        assert len(data) < office.MAX_OFFICE_BYTES
        with pytest.raises(IngestError, match="Office 文档解压后体积过大，超出安全限制。"):
            office.extract_office_text(data, ".docx")


def raster(mode, size, color, encoding):
    output = BytesIO()
    with Image.new(mode, size, color) as image:
        image.save(output, format=encoding)
    return output.getvalue()


@pytest.mark.parametrize(("suffix", "folder"), [(".docx", "word"), (".pptx", "ppt")])
def test_office_images_largest_first_filtered_and_normalized(suffix, folder):
    data = archive({
        f"{folder}/media/tiny.png": raster("RGB", (60, 72), "red", "PNG"),
        f"{folder}/media/middle.jpg": raster("CMYK", (80, 85), (0, 255, 0, 0), "JPEG"),
        f"{folder}/media/largest.webp": raster("RGBA", (100, 95), (255, 0, 0, 0), "WEBP"),
        f"{folder}/media/bad.png": b"not a PNG",
        f"{folder}/media/oversized.png": b"0" * (5 * 1024 * 1024 + 1),
        "other/media/ignored.png": raster("RGB", (100, 100), "red", "PNG"),
    })
    images = office.extract_office_images(data, suffix)
    assert [area for area, _ in images] == [100 * 95, 80 * 85]
    for _, encoded in images:
        with Image.open(BytesIO(encoded)) as image:
            assert image.format == "JPEG" and image.mode == "RGB"
            if image.size == (100, 95):
                assert image.getpixel((0, 0)) == (255, 255, 255)
    assert office.extract_office_images(data, suffix, max_images=1) == images[:1]


def test_office_images_respect_total_media_budget(monkeypatch):
    monkeypatch.setattr(office, "_MAX_TOTAL_MEDIA_BYTES", 1024)
    image = raster("RGB", (90, 90), "red", "PNG")
    data = archive({
        "word/media/first.png": image,
        "word/media/oversized.png": b"0" * 1024,
        "word/media/last.png": image,
    })
    assert len(office.extract_office_images(data, ".docx")) == 1


@pytest.fixture
def runtime(tmp_path):
    settings = Settings(
        _env_file=None, data_dir=tmp_path / "data", vault_dir=tmp_path / "vault",
        embed_model="offline", vision_api_key="test-vision-key",
    )
    db = Database(settings.db_path)
    db.init_schema()
    return dict(db=db, settings=settings, router=SynthesisRouter(),
                embed_provider=ExampleEmbedding())


async def test_ingest_office_publishes_indexes_and_deduplicates_across_names(runtime):
    data = make_docx()
    digest = sha256(data).hexdigest()
    first = await ingest.ingest_file_bytes(data, r"C:\uploads\first file.DOCX", **runtime)
    second = await ingest.ingest_office_bytes(data, "renamed.docx", **runtime)
    assert first.doc == second.doc
    assert not first.already_exists and first.indexed_vectors > 0
    assert second.already_exists and second.indexed_vectors == 0
    assert first.doc.source_url == f"feishu://file/{digest[:16]}/first%20file.DOCX"
    assert (runtime["settings"].vault_dir / first.doc.vault_path).is_file()
    [raw] = runtime["db"].list_raw_items()
    assert raw["external_id"] == f"office:{digest}"
    [request] = runtime["router"].requests
    assert request["representative"]["title"] == "归档 & 检查点"
    assert "| A\\|B |" in request["representative"]["content"]


@pytest.mark.parametrize(
    ("suffix", "part", "xml"),
    [(".docx", "word/document.xml", word_xml()), (".pptx", "ppt/slides/slide1.xml", slide_xml())],
)
async def test_ingest_image_only_office_uses_mocked_vision(runtime, monkeypatch, suffix, part, xml):
    folder = part.split("/")[0]
    data = archive({
        "docProps/core.xml": CORE,
        part: xml,
        f"{folder}/media/figure.png": raster("RGBA", (90, 95), (255, 0, 0, 0), "PNG"),
    })
    with pytest.raises(office.NoOfficeTextError) as error:
        office.extract_office_text(data, suffix)
    assert error.value.title == "归档 & 检查点"
    analyze = AsyncMock(return_value="# 识别到的图中文字")
    monkeypatch.setattr(ingest, "analyze_image", analyze)

    runtime["settings"].vision_api_key = ""
    with pytest.raises(IngestError, match="XCLAW_VISION_API_KEY"):
        await ingest.ingest_office_bytes(data, "scan" + suffix, **runtime)
    analyze.assert_not_awaited()
    assert not runtime["db"].list_raw_items()

    runtime["settings"].vision_api_key = "test-vision-key"
    await ingest.ingest_office_bytes(data, "scan" + suffix, **runtime)
    analyze.assert_awaited_once()
    assert analyze.call_args.args[0].startswith(b"\xff\xd8")
    assert analyze.call_args.kwargs["max_tokens"] == 1500
    assert analyze.call_args.kwargs["max_edge"] == 2048
    [request] = runtime["router"].requests
    assert request["representative"]["title"] == "归档 & 检查点"
    assert request["representative"]["content"] == "# 识别到的图中文字"


@pytest.mark.parametrize("suffix", ["doc", "PPT", "xls"])
async def test_ingest_office_rejects_legacy_with_conversion_guidance(runtime, suffix):
    with pytest.raises(IngestError, match="请另存为 .docx/.pptx/.xlsx 或导出为 PDF") as error:
        await ingest.ingest_office_bytes(b"", f"old.{suffix}", **runtime)
    assert str(error.value) == (
        "暂不支持旧版二进制 Office 格式（.doc/.ppt/.xls），"
        "请另存为 .docx/.pptx/.xlsx 或导出为 PDF 后再发送。"
    )


@pytest.mark.parametrize(
    ("filename", "parts"),
    [
        ("empty.docx", {"word/document.xml": word_xml()}),
        ("empty.pptx", {"ppt/slides/slide1.xml": slide_xml()}),
        ("empty.xlsx", {"xl/worksheets/sheet1.xml": worksheet()}),
    ],
)
async def test_ingest_office_rejects_empty_documents(runtime, filename, parts):
    with pytest.raises(IngestError, match="Office 文档未检测到可提取文字或内嵌图片，暂无法解析。"):
        await ingest.ingest_office_bytes(archive(parts), filename, **runtime)

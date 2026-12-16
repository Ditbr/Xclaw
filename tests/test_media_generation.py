"""Offline coverage for generated chat images and files."""

import asyncio
import json
import os
import random
import socket
import traceback
from base64 import b64encode
from email import policy
from email.parser import BytesParser
from io import BytesIO
from unittest.mock import AsyncMock, Mock
from zipfile import ZipFile

import httpx
import pytest
from PIL import Image
from pydantic import ValidationError

from xclaw.config import Settings
from xclaw.llm.image_gen import (
    MAX_IMAGE_EDIT_BYTES,
    GeneratedImage,
    ImageTimeoutError,
    _prepare_edit_input,
    edit_image_bytes,
    generate_image_bytes,
)
from xclaw.pipeline.export import (
    LATEST_IMAGE_PREFIX,
    MAX_ARTIFACT_BYTES,
    build_export_bytes,
    cleanup_generated_artifacts,
    sanitize_export_filename,
    save_chat_artifact,
    save_generated_artifact,
)
from xclaw.pipeline.office import extract_office_text
from xclaw.storage.db import Database
from xclaw.tools import media
from xclaw.tools.registry import ToolError, ToolRegistry

TABLE = "| 名称 | 都市 |\n| --- | :---: |\n| 小王 | 上海 |"


@pytest.mark.parametrize(("setting", "value"), [
    ("generated_artifact_max_age_days", 0),
    ("generated_artifact_max_files", 0),
    ("generated_artifact_max_total_mb", 0),
    ("qq_progress_notice_seconds", -1),
    ("qq_progress_notice_seconds", float("inf")),
    ("qq_progress_notice_seconds", float("nan")),
])
def test_invalid_artifact_retention_and_progress_settings(setting, value):
    with pytest.raises(ValidationError, match=setting):
        Settings(_env_file=None, **{setting: value})


@pytest.mark.parametrize(("max_files", "max_total_bytes"), [(2, 100), (50, 12)])
def test_cleanup_generated_artifacts_counts_protected_files(tmp_path, max_files, max_total_bytes):
    now = 2_000_000
    directory = tmp_path / "generated"
    assert cleanup_generated_artifacts(tmp_path, now=now) == 0
    directory.mkdir()
    for name, age in [
        ("latest.png", 30 * 86400), ("expired.txt", 15 * 86400),
        ("old.md", 2), ("new.txt", 1),
    ]:
        file = directory / name
        file.write_bytes(b"report")
        os.utime(file, (now - age, now - age))
    (directory / "subdir").mkdir()
    (directory / "symlink.txt").symlink_to(directory / "new.txt")
    (directory / "broken.txt").symlink_to(directory / "missing.txt")

    assert cleanup_generated_artifacts(
        tmp_path, protected_names={"latest.png", "missing.png"}, now=now,
        max_files=max_files, max_total_bytes=max_total_bytes,
    ) == 2
    assert {file.name for file in directory.iterdir()} == {
        "latest.png", "new.txt", "subdir", "symlink.txt", "broken.txt",
    }
    assert cleanup_generated_artifacts(
        tmp_path, protected_names={"latest.png"}, now=now, max_files=1, max_total_bytes=1,
    ) == 1
    assert (directory / "latest.png").read_bytes() == b"report"


def test_cleanup_skips_symlinked_generated_directory(tmp_path):
    target = tmp_path / "other"
    target.mkdir()
    outside = target / "outside.txt"
    outside.write_bytes(b"keep")
    (tmp_path / "generated").symlink_to(target, target_is_directory=True)
    assert cleanup_generated_artifacts(tmp_path, max_total_bytes=1) == 0
    assert outside.read_bytes() == b"keep"


def test_app_settings_prefix_is_literal_and_ignores_empty_values(settings):
    db = Database(settings.db_path)
    db.init_schema()
    for key, value in [
        ("chat_latest_image:qq:group:g", "one.jpg"),
        ("chat_latest_image:qq:c2c:u", "two.jpg"),
        ("chat_latest_image:feishu", "one.jpg"),
        ("chat_latest_image:empty", ""),
        ("chatXlatest_image:other", "no.jpg"),
    ]:
        db.set_app_setting(key, value)
    assert db.list_app_setting_values_by_prefix(LATEST_IMAGE_PREFIX) == {"one.jpg", "two.jpg"}


def test_pdf_export_wraps_and_extracts_paginated_markdown():
    from pypdf import PdfReader

    content = (
        "# 中文 Heading\n## 第二节 Section\n### 详情 Details\n"
        "- 项目 Bullet\n---\n"
        "| 名称 | City |\n| --- | --- |\n| 小王 | Shanghai |\n\n"
        "```python\n    print('中文')\n# remains code\n```\n"
        "公式 $x^2 \\geq 0$ 😀 after\ud800\n"
        + ("长" * 75) + "\n"
        + "".join(f"正文 Paragraph {number}\n" for number in range(100))
    )
    data = build_export_bytes(content, ".pdf", title="研究报告 Research")
    assert data.startswith(b"%PDF-1.4")
    reader = PdfReader(BytesIO(data), strict=True)
    assert len(reader.pages) >= 3
    pages = [page.extract_text() for page in reader.pages]
    assert "研究报告 Research\n中文 Heading\n第二节 Section\n详情 Details" in pages[0]
    assert "• 项目 Bullet" in pages[0]
    assert "名称 City\n小王 Shanghai" in pages[0]
    assert "    print('中文')\n# remains code" in pages[0]
    assert "公式 x² ≥ 0 after" in pages[0].replace("  ", " ")
    assert "😀" not in pages[0]
    assert "长" * 45 + "\n" + "长" * 30 in pages[0]
    assert "正文 Paragraph 99" in pages[-1]
    for number, (page, text) in enumerate(zip(reader.pages, pages, strict=True), 1):
        assert (page.mediabox.width, page.mediabox.height) == (595, 842)
        assert page["/Contents"]["/Filter"] == "/FlateDecode"
        assert page["/Resources"]["/Font"]["/F1"]["/Encoding"] == "/UniGB-UTF16-H"
        assert text.splitlines()[-1] == f"{number} / {len(pages)}"


def test_pdf_export_checks_size_limit(monkeypatch):
    monkeypatch.setattr("xclaw.pipeline.export.MAX_ARTIFACT_BYTES", 100)
    with pytest.raises(ValueError, match="100-byte size limit"):
        build_export_bytes("中文", "pdf")


async def test_generate_file_delivers_pdf_and_prunes_unprotected_artifacts(settings):
    from pypdf import PdfReader

    settings.generated_artifact_max_files = 2
    db = Database(settings.db_path)
    db.init_schema()
    latest = save_generated_artifact(settings.data_dir, "active.png", b"active")
    inactive = save_generated_artifact(settings.data_dir, "old.txt", b"inactive")
    os.utime(latest, (0, 0))
    db.set_app_setting(f"{LATEST_IMAGE_PREFIX}qq:c2c:user", latest.name)
    send = AsyncMock()
    registry = ToolRegistry()
    media.register_media_tools(
        registry, settings=settings, db=db, on_send_image=None, on_send_file=send,
    )

    result = await registry.call(
        "generate_file", {"filename": "中文.pdf", "content": "中文 English"},
    )
    data, filename = send.await_args.args
    assert result == {"ok": True, "result": {
        "status": "sent", "format": ".pdf", "filename": "中文.pdf", "bytes": len(data),
    }}
    assert "中文 English" in PdfReader(BytesIO(data)).pages[0].extract_text()
    assert (settings.data_dir / "generated" / filename).read_bytes() == data
    assert latest.read_bytes() == b"active"
    assert not inactive.exists()


async def test_generated_image_remains_editable_if_pruned_during_delivery(settings, monkeypatch):
    settings.generated_artifact_max_files = 1
    db = Database(settings.db_path)
    db.init_schema()
    monkeypatch.setattr(media, "generate_image_bytes", AsyncMock(return_value=GeneratedImage(
        b"the delivered image", "image/png", "image.png",
    )))

    async def send_image(data, filename):
        assert data == b"the delivered image"
        save_chat_artifact(settings, db, "report.txt", b"report")
        save_chat_artifact(settings, db, filename, b"another chat's image")

    registry = ToolRegistry()
    media.register_media_tools(
        registry, settings=settings, db=db, on_send_image=send_image, on_send_file=None,
        latest_image_chat_id="qq:group:team",
    )
    assert (await registry.call("generate_image", {"prompt": "Draw a cat"}))["ok"]
    latest = db.get_app_setting(f"{LATEST_IMAGE_PREFIX}qq:group:team")
    assert latest
    assert (settings.data_dir / "generated" / latest).read_bytes() == b"the delivered image"


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        data_dir=tmp_path,
        l1_base_url="https://gateway.example/v1",
        l1_api_key="test-provider-key",
    )


def png(*, large=False):
    image = (
        Image.frombytes("RGBA", (1024, 1024), random.Random(0).randbytes(4 * 1024 * 1024))
        if large
        else Image.new("RGB", (16, 16), "blue")
    )
    output = BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


@pytest.mark.parametrize("large", [False, True])
async def test_generate_image_base64_and_trace(settings, large):
    raw = png(large=large)
    db = Database(settings.db_path)
    db.init_schema()

    def provider(request):
        assert str(request.url) == "https://gateway.example/v1/images/generations"
        assert request.headers["authorization"] == "Bearer test-provider-key"
        assert json.loads(request.content) == {
            "model": "qwen-image-2.1",
            "prompt": "画一只猫",
            "size": "1024x768",
        }
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "b64_json": b64encode(raw).decode(),
                        "revised_prompt": "一只猫",
                    }
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        image = await generate_image_bytes(
            " 画一只猫 ",
            size="1024x768",
            settings=settings,
            db=db,
            run_id="run",
            client=client,
        )
    if large:
        assert len(raw) > 3 * 1024 * 1024
        assert len(image.data) < len(raw)
        assert len(image.data) <= 3 * 1024 * 1024
        assert (image.mime, image.filename) == ("image/jpeg", "generated.jpg")
        with Image.open(BytesIO(image.data)) as decoded:
            assert (decoded.format, decoded.mode) == ("JPEG", "RGB")
    else:
        assert (image.data, image.mime, image.filename) == (raw, "image/png", "generated.png")
    assert image.revised_prompt == "一只猫"
    with db.connect() as connection:
        trace = connection.execute("SELECT * FROM traces").fetchone()
    assert (trace["run_id"], trace["span_name"], trace["model"], trace["status"]) == (
        "run",
        "llm.image_gen",
        "qwen-image-2.1",
        "ok",
    )
    assert trace["latency_ms"] > 0
    assert json.loads(trace["meta_json"]) == {
        "size": "1024x768",
        "bytes": len(image.data),
        "mime": image.mime,
    }


@pytest.mark.parametrize("case", ["public", "private", "redirect", "http", "oversize"])
@pytest.mark.parametrize("operation", ["generate", "edit"])
async def test_image_download_is_public_https_and_bounded(settings, monkeypatch, case, operation):
    def resolve(host, port, *, type):
        ip = "127.0.0.1" if host == "private.example" else "93.184.216.34"
        return [(socket.AF_INET, type, 0, "", (ip, port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    urls = {
        "private": "https://private.example/image.png",
        "http": "http://cdn.example/image.png",
    }
    raw = png()
    downloads = []

    def request_handler(request):
        if request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "url": urls.get(case, "https://cdn.example/image.png"),
                        }
                    ]
                },
            )
        downloads.append(request)
        assert request.url.host == "93.184.216.34"
        assert request.headers["host"] == "cdn.example"
        assert request.extensions["sni_hostname"] == "cdn.example"
        assert "Authorization" not in request.headers
        if case == "redirect":
            return httpx.Response(302, headers={"location": "https://private.example/image"})
        if case == "oversize":
            return httpx.Response(200, content=b"a" * (10 * 1024 * 1024 + 1))
        return httpx.Response(200, content=raw)

    async with httpx.AsyncClient(transport=httpx.MockTransport(request_handler)) as client:
        if operation == "edit":
            call = edit_image_bytes(raw, "cat", settings=settings, client=client)
        else:
            call = generate_image_bytes("cat", settings=settings, client=client)
        if case == "public":
            assert (await call).data == raw
        else:
            with pytest.raises(ValueError, match="public HTTPS URL"):
                await call
    assert len(downloads) == (0 if case in {"private", "http"} else 1)


@pytest.mark.parametrize(
    ("base", "configured_proxy", "expected_proxy"),
    [
        ("", "", "http://proxy.example:8080"),
        ("https://gateway.example/v1/", "", "http://proxy.example:8080"),
        ("https://direct.example/v1", "", None),
        (
            "https://direct.example/v1",
            "http://direct-proxy.example:8080",
            "http://direct-proxy.example:8080",
        ),
    ],
)
async def test_image_proxy_resolution(
    settings, monkeypatch, base, configured_proxy, expected_proxy
):
    settings.image_gen_base_url = base
    settings.image_gen_api_key = "explicit-key"
    settings.llm_proxy_url = "http://proxy.example:8080"
    settings.image_gen_proxy_url = configured_proxy
    real_client = httpx.AsyncClient

    def provider(request):
        assert (
            str(request.url) == (base or settings.l1_base_url).rstrip("/") + "/images/generations"
        )
        assert request.headers["authorization"] == "Bearer explicit-key"
        return httpx.Response(200, json={"data": [{"b64_json": b64encode(png()).decode()}]})

    def factory(*, proxy, trust_env):
        assert proxy == expected_proxy
        assert trust_env is False
        return real_client(transport=httpx.MockTransport(provider))

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    await generate_image_bytes("cat", settings=settings)


@pytest.mark.parametrize("failure", ["network", "http", "payload", "invalid_image"])
async def test_image_errors_are_redacted_and_traced(settings, failure, caplog):
    db = Database(settings.db_path)
    db.init_schema()
    secrets = "test-provider-key proxy-password"

    def provider(request):
        if failure == "network":
            raise httpx.ConnectError(secrets, request=request)
        if failure == "http":
            return httpx.Response(401, text=secrets)
        if failure == "payload":
            return httpx.Response(200, json={"data": [{"b64_json": secrets}]})
        return httpx.Response(
            200, json={"data": [{"b64_json": b64encode(secrets.encode()).decode()}]}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        with pytest.raises(ValueError, match="[Ii]mage") as error:
            await generate_image_bytes("cat", settings=settings, client=client, db=db)
    with db.connect() as connection:
        trace = connection.execute("SELECT status, meta_json FROM traces").fetchone()
    assert trace["status"] == "error"
    output = "".join(traceback.format_exception(error.value)) + caplog.text + trace["meta_json"]
    assert all(secret not in output for secret in secrets.split())


async def test_image_validates_settings_and_arguments(settings):
    settings.l1_api_key = ""
    for prompt, size, error in [
        (" ", "1024x1024", "prompt"),
        ("x" * 2001, "1024x1024", "prompt"),
        ("cat", "1x1", "size"),
        ("cat", "512x512", "XCLAW_IMAGE_GEN_API_KEY"),
    ]:
        with pytest.raises(ValueError, match=error):
            await generate_image_bytes(prompt, size=size, settings=settings)


@pytest.mark.parametrize(("edit_model", "expected_model"), [
    ("  custom-edit  ", "custom-edit"),
    ("  ", "qwen-image-2.1"),
])
async def test_edit_image_multipart_normalizes_webp_and_records_trace(
    settings, edit_model, expected_model,
):
    settings.image_edit_model = edit_model
    db = Database(settings.db_path)
    db.init_schema()
    source = BytesIO()
    Image.new("RGBA", (2400, 1200), (50, 100, 150, 120)).save(source, "WEBP", lossless=True)
    raw = png()

    def provider(request):
        assert request.method == "POST"
        assert str(request.url) == "https://gateway.example/v1/images/edits"
        assert request.headers["authorization"] == "Bearer test-provider-key"
        content_type = request.headers["content-type"]
        assert content_type.startswith("multipart/form-data; boundary=")
        message = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {content_type}\r\n\r\n".encode() + request.content,
        )
        parts = {part.get_param("name", header="content-disposition"): part
                 for part in message.iter_parts()}
        upload = parts.pop("image")
        assert {name: part.get_payload(decode=True).decode() for name, part in parts.items()} == {
            "model": expected_model, "prompt": "改成油画", "size": "768x1024",
        }
        assert (upload.get_filename(), upload.get_content_type()) == ("input.png", "image/png")
        with Image.open(BytesIO(upload.get_payload(decode=True))) as image:
            assert (image.format, image.mode, image.size) == ("PNG", "RGBA", (1600, 800))
            assert image.getpixel((0, 0))[3] == 120
        return httpx.Response(200, json={"data": [{"b64_json": b64encode(raw).decode()}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        edited = await edit_image_bytes(
            source.getvalue(), "  改成油画  ", size="768x1024",
            settings=settings, db=db, run_id="edit-run", client=client,
        )
    assert edited == GeneratedImage(raw, "image/png", "edited.png")
    with db.connect() as connection:
        trace = connection.execute("SELECT * FROM traces").fetchone()
    assert (trace["run_id"], trace["span_name"], trace["model"], trace["status"]) == (
        "edit-run", "llm.image_edit", expected_model, "ok",
    )
    assert json.loads(trace["meta_json"]) == {
        "size": "768x1024", "mime": "image/png", "bytes": len(raw),
    }


def test_edit_input_applies_exif_orientation():
    source = BytesIO()
    exif = Image.Exif()
    exif[274] = 6
    Image.new("RGB", (1800, 900), "red").save(source, "JPEG", exif=exif)
    data, filename, mime = _prepare_edit_input(source.getvalue())
    assert (filename, mime) == ("input.png", "image/png")
    with Image.open(BytesIO(data)) as image:
        assert (image.mode, image.size) == ("RGB", (800, 1600))
        assert image.getexif().get(274) is None


def test_edit_input_falls_back_to_jpeg_when_png_is_too_large():
    source = png(large=True)
    assert len(source) > 4 * 1024 * 1024
    data, filename, mime = _prepare_edit_input(source)
    assert (filename, mime) == ("input.jpg", "image/jpeg")
    assert len(data) <= 4 * 1024 * 1024
    with Image.open(BytesIO(data)) as image:
        assert (image.format, image.mode, image.size) == ("JPEG", "RGB", (1024, 1024))


async def test_edit_rejects_invalid_input_before_request(settings):
    large = BytesIO()
    Image.new("L", (5001, 5000)).save(large, "PNG")

    def provider(_):
        pytest.fail("An invalid edit must not reach the provider")

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        for raw, prompt, size, error in [
            (b"", "edit", "512x512", "non-empty"),
            (b"x" * (MAX_IMAGE_EDIT_BYTES + 1), "edit", "512x512", "10 MiB"),
            (b"not an image", "edit", "512x512", "invalid"),
            (large.getvalue(), "edit", "512x512", "25 million pixels"),
            (png(), " ", "512x512", "prompt"),
            (png(), "edit", "1x1", "size"),
        ]:
            with pytest.raises(ValueError, match=error):
                await edit_image_bytes(raw, prompt, size=size, settings=settings, client=client)


@pytest.mark.parametrize("failure", ["http", "timeout", "deadline"])
async def test_edit_provider_failures_are_redacted_and_traced(settings, failure):
    settings.image_gen_timeout_seconds = 0.05 if failure == "deadline" else 10
    db = Database(settings.db_path)
    db.init_schema()

    async def provider(request):
        if failure == "deadline":
            await asyncio.Event().wait()
        if failure == "timeout":
            raise httpx.ReadTimeout("secret", request=request)
        return httpx.Response(429, content=b"secret")

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        error_type = ValueError if failure == "http" else ImageTimeoutError
        message = "HTTP 429" if failure == "http" else "editing timed out"
        with pytest.raises(error_type, match=message) as error:
            await edit_image_bytes(png(), "edit", settings=settings, db=db, client=client)
    assert "secret" not in "".join(traceback.format_exception(error.value))
    with db.connect() as connection:
        assert tuple(connection.execute("SELECT span_name, status FROM traces").fetchone()) == (
            "llm.image_edit", "error",
        )


def test_text_export_formats():
    assert build_export_bytes("正文", ".md", title="标题") == "# 标题\n\n正文".encode()
    assert build_export_bytes("# 已有标题", "md", title="另一标题") == "# 已有标题".encode()
    assert build_export_bytes("正文", "txt", title="标题") == "正文".encode()
    assert build_export_bytes('{"名":"王"}', "json") == '{\n  "名": "王"\n}'.encode()
    assert json.loads(build_export_bytes("正文", ".json", title="标题")) == {
        "title": "标题",
        "content": "正文",
    }
    assert build_export_bytes(TABLE, ".csv") == "名称,都市\r\n小王,上海\r\n".encode("utf-8-sig")
    original = '"小,王",上海\n'
    assert build_export_bytes(original, ".csv") == original.encode("utf-8-sig")


@pytest.mark.parametrize(
    ("fmt", "source", "expected", "part", "markup"),
    [
        (
            ".docx",
            f"# 章\n## 节\n### 小节\n段落\n- 条目\n\n{TABLE}",
            ("# 章", "## 节", "### 小节", "段落", "条目", "| 小王 | 上海 |"),
            "word/document.xml",
            (b"<w:tbl>", b"<w:numPr>", b"Heading3"),
        ),
        (
            ".xlsx",
            TABLE,
            ("名称", "小王", "上海"),
            "xl/worksheets/sheet1.xml",
            (b'r="B2"', b't="s"'),
        ),
        (
            ".xlsx",
            'Name,City\n"A,B",Shanghai',
            ("A,B", "Shanghai"),
            "xl/sharedStrings.xml",
            (b"A,B",),
        ),
        (
            ".pptx",
            "# 封面\n介绍\n## 正文\n内容\n---\n结束",
            ("封面", "介绍", "正文", "内容", "结束"),
            "ppt/slides/slide2.xml",
            (b"<p:sp>", b"<p:txBody>", b"<a:p>"),
        ),
    ],
)
def test_office_export_round_trips(fmt, source, expected, part, markup):
    title = "标题/[A] & B"
    data = build_export_bytes(source, fmt, title=title)
    actual_title, content = extract_office_text(data, fmt)
    assert actual_title == title
    assert all(fragment in content for fragment in expected)
    with ZipFile(BytesIO(data)) as archive:
        xml = archive.read(part)
        assert all(fragment in xml for fragment in markup)
        if fmt == ".xlsx":
            assert 'name="标题__A_ &amp; B"'.encode() in archive.read("xl/workbook.xml")


def test_presentation_caps_slides():
    source = "\n".join(f"## 第 {n} 页\n正文" for n in range(1, 33))
    _, content = extract_office_text(build_export_bytes(source, ".pptx"), ".pptx")
    assert "第 30 页" in content
    assert "第 31 页" not in content


@pytest.mark.parametrize(
    ("filename", "fmt", "expected"),
    [
        ("../evil.docx", "", ("evil.docx", ".docx")),
        ("C:\\tmp\\bad..\x00name?.TXT", " CSV ", ("bad_name_.csv", ".csv")),
        (".xlsx", "", ("generated.xlsx", ".xlsx")),
        ("../", "", ("generated.md", ".md")),
        ("CON.docx", "", ("_CON.docx", ".docx")),
        ("a" * 100 + ".pptx", "", ("a" * 60 + ".pptx", ".pptx")),
    ],
)
def test_filename_sanitization(filename, fmt, expected):
    assert sanitize_export_filename(filename, fmt) == expected


def test_artifact_storage_prunes_and_keeps_duplicate_names_separate(tmp_path):
    first = save_generated_artifact(tmp_path, "same.md", b"first", max_files=2)
    second = save_generated_artifact(tmp_path, "same.md", b"second", max_files=2)
    assert first != second
    assert (first.read_bytes(), second.read_bytes()) == (b"first", b"second")
    third = save_generated_artifact(tmp_path, "third.md", b"third", max_files=2)
    assert third.parent == tmp_path / "generated"
    assert set(third.parent.iterdir()) == {second, third}
    with pytest.raises(ValueError, match="Invalid"):
        save_generated_artifact(tmp_path, "../unsafe.md", b"test")
    with pytest.raises(ValueError, match="size limit"):
        save_generated_artifact(tmp_path, "large.txt", b"x" * (MAX_ARTIFACT_BYTES + 1))
    with pytest.raises(ValueError, match="Unsupported"):
        sanitize_export_filename("script.exe")


async def test_media_tools_limit_parallel_calls_per_turn(settings, monkeypatch):
    generate = AsyncMock(return_value=GeneratedImage(b"image", "image/png", "generated.png"))
    monkeypatch.setattr(media, "generate_image_bytes", generate)
    registry = ToolRegistry()
    send_image, send_file = AsyncMock(), AsyncMock()
    media.register_media_tools(
        registry,
        settings=settings,
        db=None,
        on_send_image=send_image,
        on_send_file=send_file,
        run_id="turn",
    )
    images = await asyncio.gather(
        *[registry.call("generate_image", {"prompt": "cat"}) for _ in range(3)]
    )
    files = await asyncio.gather(
        *[
            registry.call("generate_file", {"filename": "../report.txt", "content": "hello"})
            for _ in range(4)
        ]
    )
    assert images[0]["result"] == {
        "status": "sent",
        "filename": "generated.png",
        "bytes": 5,
        "size": "1024x1024",
    }
    assert files[0]["result"] == {
        "status": "sent",
        "filename": "report.txt",
        "bytes": 5,
        "format": ".txt",
    }
    assert images[-1] == {"ok": False, "error": "Only 2 images can be generated per turn"}
    assert files[-1] == {"ok": False, "error": "Only 3 files can be generated per turn"}
    assert generate.await_count == send_image.await_count == 2
    assert generate.await_args.kwargs["run_id"] == "turn"
    assert send_file.await_count == 3
    assert len(list((settings.data_dir / "generated").iterdir())) == 5


async def test_media_daily_quota_callback_blocks_image_operations(settings, monkeypatch):
    generate, edit = AsyncMock(), AsyncMock()
    monkeypatch.setattr(media, "generate_image_bytes", generate)
    monkeypatch.setattr(media, "edit_image_bytes", edit)
    send_image, send_file = AsyncMock(), AsyncMock()
    check = Mock(side_effect=ToolError("daily quota exhausted"))
    registry = ToolRegistry()
    media.register_media_tools(
        registry, settings=settings, db=None, on_send_image=send_image, on_send_file=send_file,
        get_latest_image=AsyncMock(return_value=b"existing image"),
        check_daily_media_quota=check,
    )
    for name in ("generate_image", "edit_image"):
        assert await registry.call(name, {"prompt": "cat"}) == {
            "ok": False, "error": "daily quota exhausted",
        }
    assert (await registry.call("generate_file", {"filename": "ok.txt", "content": "ok"}))["ok"]
    assert check.call_count == 2
    generate.assert_not_awaited()
    edit.assert_not_awaited()
    send_image.assert_not_awaited()
    send_file.assert_awaited_once()


@pytest.mark.parametrize(("tool", "args", "limit"), [
    ("generate_image", {"prompt": "cat"}, 2),
    ("generate_file", {"filename": "cat.md", "content": "cat"}, 3),
])
async def test_media_tools_retry_failed_delivery_without_spending_success_quota(
    settings, monkeypatch, tool, args, limit,
):
    generate = AsyncMock(return_value=GeneratedImage(b"image", "image/png", "generated.png"))
    monkeypatch.setattr(media, "generate_image_bytes", generate)
    send = AsyncMock(side_effect=[RuntimeError("temporary failure"), *([None] * limit)])
    registry = ToolRegistry()
    media.register_media_tools(
        registry, settings=settings, db=None, on_send_image=send, on_send_file=send,
    )

    results = await asyncio.gather(*[registry.call(tool, args) for _ in range(limit + 1)])
    assert sum(result["ok"] for result in results) == limit
    assert [result["error"] for result in results if not result["ok"]] == [
        "Could not deliver the generated attachment in this chat",
    ]
    assert await registry.call(tool, args) == {
        "ok": False,
        "error": f"Only {limit} {tool.removeprefix('generate_')}s can be generated per turn",
    }
    assert send.await_count == limit + 1


@pytest.mark.parametrize(("kind", "args", "invalid", "limit"), [
    ("image", {"prompt": "cat"}, [{"size": "invalid"}, {"prompt": "   "}], 4),
    ("file", {"filename": "cat.md", "content": "cat"}, [{"filename": "bad.exe"}], 6),
])
async def test_media_tools_retry_limit_excludes_invalid_arguments(
    settings, monkeypatch, kind, args, invalid, limit,
):
    generate = AsyncMock(side_effect=ValueError("Image generation provider request failed"))
    monkeypatch.setattr(media, "generate_image_bytes", generate)
    send = AsyncMock(side_effect=RuntimeError("temporary delivery failure"))
    registry = ToolRegistry()
    media.register_media_tools(
        registry, settings=settings, db=None, on_send_image=send, on_send_file=send,
    )
    tool = f"generate_{kind}"

    for _ in range(limit):
        for overrides in invalid:
            result = await registry.call(tool, args | overrides)
            assert not result["ok"]
            assert result["error"].startswith(("Unsupported", "Image prompt must contain"))
    generate.assert_not_awaited()
    send.assert_not_awaited()

    error = (
        "Image generation provider request failed" if kind == "image"
        else "Could not deliver the generated attachment in this chat"
    )
    for _ in range(limit):
        assert await registry.call(tool, args) == {"ok": False, "error": error}
    assert await registry.call(tool, args) == {
        "ok": False,
        "error": f"{kind.capitalize()} generation retry limit reached for this turn",
    }
    assert (generate if kind == "image" else send).await_count == limit


async def test_media_tools_return_clean_errors(settings, caplog):
    settings.l1_api_key = ""
    registry = ToolRegistry()
    media.register_media_tools(
        registry,
        settings=settings,
        db=None,
        on_send_image=AsyncMock(),
        on_send_file=AsyncMock(side_effect=RuntimeError("private response body")),
    )
    image = await registry.call("generate_image", {"prompt": "cat"})
    assert not image["ok"] and "XCLAW_IMAGE_GEN_API_KEY" in image["error"]
    invalid = await registry.call("generate_file", {"filename": "bad.exe", "content": "test"})
    assert not invalid["ok"] and "Unsupported" in invalid["error"]
    delivery = await registry.call("generate_file", {"filename": "good.md", "content": "test"})
    assert delivery == {
        "ok": False,
        "error": "Could not deliver the generated attachment in this chat",
    }
    assert "Could not deliver generated attachment (RuntimeError)" in caplog.messages
    assert "private response body" not in caplog.text


async def test_edit_tool_can_follow_generation_and_shares_success_quota(settings, monkeypatch):
    generate = AsyncMock(return_value=GeneratedImage(b"generated", "image/png", "generated.png"))
    edit = AsyncMock(return_value=GeneratedImage(b"edited", "image/png", "edited.png"))
    monkeypatch.setattr(media, "generate_image_bytes", generate)
    monkeypatch.setattr(media, "edit_image_bytes", edit)
    latest = None

    async def get_latest():
        return latest.read_bytes() if latest else None

    def remember(path):
        nonlocal latest
        latest = path

    registry = ToolRegistry()
    send = AsyncMock()
    media.register_media_tools(
        registry, settings=settings, db=None, on_send_image=send, on_send_file=None,
        get_latest_image=get_latest, on_image_saved=remember, run_id="turn",
    )
    for _ in range(5):
        assert await registry.call("edit_image", {"prompt": "fix"}) == {
            "ok": False,
            "error": "No recent image found in this chat to edit. "
                     "Ask the user to send or generate an image first.",
        }
    assert (await registry.call("generate_image", {"prompt": "create"}))["ok"]
    assert latest.read_bytes() == b"generated"
    edited = await registry.call("edit_image", {"prompt": " fix ", "size": "768x1024"})
    assert edited["result"] == {
        "status": "sent", "filename": "edited.png", "bytes": 6, "size": "768x1024",
    }
    assert latest.read_bytes() == b"edited"
    edit.assert_awaited_once_with(
        b"generated", "fix", size="768x1024", settings=settings, db=None, run_id="turn",
    )
    assert send.await_count == 2
    for tool in ("generate_image", "edit_image"):
        assert await registry.call(tool, {"prompt": "again"}) == {
            "ok": False, "error": "Only 2 images can be generated per turn",
        }


async def test_edit_and_generate_share_attempt_quota(settings, monkeypatch):
    generate = AsyncMock(side_effect=ValueError("generation failed"))
    edit = AsyncMock(side_effect=ValueError("edit failed"))
    source = AsyncMock(return_value=b"upload")
    monkeypatch.setattr(media, "generate_image_bytes", generate)
    monkeypatch.setattr(media, "edit_image_bytes", edit)
    registry = ToolRegistry()
    remember = AsyncMock()
    send = AsyncMock()
    media.register_media_tools(
        registry, settings=settings, db=None, on_send_image=send, on_send_file=None,
        get_latest_image=source, on_image_saved=remember,
    )
    for _ in range(5):
        assert not (await registry.call("edit_image", {"prompt": "ok", "size": "bad"}))["ok"]
        assert not (await registry.call("edit_image", {"prompt": "  "}))["ok"]
    source.assert_not_awaited()
    for _ in range(2):
        assert (await registry.call("edit_image", {"prompt": "fix"}))["error"] == "edit failed"
        assert (await registry.call("generate_image", {"prompt": "draw"}))["error"] == (
            "generation failed"
        )
    for tool in ("generate_image", "edit_image"):
        assert await registry.call(tool, {"prompt": "again"}) == {
            "ok": False, "error": "Image generation retry limit reached for this turn",
        }
    assert generate.await_count == edit.await_count == 2
    remember.assert_not_awaited()
    send.assert_not_awaited()

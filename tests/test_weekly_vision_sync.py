"""Offline integration coverage for weekly reports, vision, and vault Git sync."""

import asyncio
import json
import subprocess
import sys
from base64 import b64decode, b64encode
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from io import BytesIO
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import openai
import pytest
import yaml
from PIL import Image
from test_feishu import PatchingMessenger
from typer.testing import CliRunner

from xclaw.channels import core, feishu
from xclaw.cli import app
from xclaw.config import FEISHU_DIGEST_CHAT_KEY, Settings
from xclaw.llm.image_gen import MAX_IMAGE_EDIT_BYTES
from xclaw.llm.vision import (
    _MAX_IMAGE_BYTES,
    analyze_image,
    detect_image_mime,
    prepare_image_for_vision,
)
from xclaw.models import DocumentRecord, DocumentTier
from xclaw.observability.queries import overview
from xclaw.pipeline import weekly
from xclaw.storage.db import Database
from xclaw.storage.vault import MarkdownVault
from xclaw.storage.vault_sync import sync_vault_git

PNG = b"\x89PNG\r\n\x1a\n" + b"offline-image"
NOW = datetime(2026, 1, 1, 12, tzinfo=UTC)


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("EMBED_API_KEY", "VISION_API_KEY", "FEISHU_DEFAULT_CHAT_ID"):
        monkeypatch.setenv(f"XCLAW_{name}", "")
    monkeypatch.setenv("XCLAW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XCLAW_VAULT_DIR", str(tmp_path / "vault"))
    settings = Settings()
    settings.ensure_directories()
    db = Database(settings.db_path)
    db.init_schema()
    return db, MarkdownVault(settings.vault_dir), settings


def save_note(
    db: Database,
    doc_id: str,
    created_at: datetime,
    tier: DocumentTier = DocumentTier.NOTE,
    *,
    summary: str = "Replay offsets",
    body_markdown: str = "Replay details",
) -> DocumentRecord:
    doc = DocumentRecord(
        doc_id=doc_id,
        doc_tier=tier,
        title=f"Replay {doc_id}",
        source_type="rss",
        source_url="https://example.test/",
        summary=summary,
        body_markdown=body_markdown,
        vault_path=f"notes/{doc_id}.md",
        created_at=created_at,
    )
    db.upsert_document_with_chunks(doc, [doc.body_markdown])
    return doc


def weekly_router():
    output = weekly.WeeklySynthesisOutput(
        title="游标恢复趋势",
        executive_summary="两篇笔记都强调以游标恢复消费。",
        themes=[
            weekly.WeeklyTheme(
                theme="重放机制",
                summary="对比两个实现。[[invented-link]]",
                doc_ids=["note-new", "invented-id", "note-old", "note-new"],
            )
        ],
        cross_note_trends=["重试机制趋同。"],
        actionable_takeaways=["测试消费偏移量回滚。"],
    )
    return SimpleNamespace(complete_structured=AsyncMock(return_value=output))


async def test_weekly_empty_window_is_a_noop(runtime):
    db, vault, settings = runtime
    save_note(db, "too-old", NOW - timedelta(days=8))
    save_note(db, "existing-digest", NOW, DocumentTier.DIGEST)
    save_note(db, "inbox", NOW, DocumentTier.INBOX)
    router = weekly_router()
    embedder = SimpleNamespace(embed=AsyncMock())
    result = await weekly.run_weekly_synthesis(
        db, vault, settings, now=NOW, router=router, embed_provider=embedder
    )
    assert result == weekly.WeeklyResult(result.run_id, None, 0, 7, 0)
    router.complete_structured.assert_not_awaited()
    embedder.embed.assert_not_awaited()
    assert list((vault.vault_dir / "digests").iterdir()) == []
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM pipeline_runs").fetchone()[0] == 0


@pytest.mark.parametrize("days", [0, 91])
async def test_weekly_rejects_invalid_window(runtime, days):
    with pytest.raises(ValueError, match="between 1 and 90"):
        await weekly.run_weekly_synthesis(*runtime, days=days)


async def test_weekly_clusters_recent_notes_and_indexes_digest(runtime):
    db, vault, settings = runtime
    old = save_note(
        db, "note-old", NOW - timedelta(days=7),
        summary="摘要" * 400, body_markdown="笔记正文" * 400,
    )
    new = save_note(db, "note-new", NOW - timedelta(days=1))
    save_note(db, "too-old", old.created_at - timedelta(microseconds=1))
    save_note(db, "inbox", NOW, DocumentTier.INBOX)
    assert db.list_notes_since("2025-12-25T12:00:00Z", limit=1) == [new]
    assert db.list_notes_since(old.created_at.isoformat()) == [new, old]

    router = weekly_router()
    embedder = SimpleNamespace(
        embed=AsyncMock(side_effect=lambda texts, **_: [[1.0, 0.0] for _ in texts])
    )
    # The report should preserve full vector coverage in an already indexed workspace.
    await weekly.index_document_chunks(db, embedder, settings.embed_model, run_id="existing")
    embedder.embed.reset_mock()
    result = await weekly.run_weekly_synthesis(
        db, vault, settings, now=NOW, router=router, embed_provider=embedder
    )

    (messages, schema), options = router.complete_structured.await_args
    assert "跨笔记聚类" in messages[0]["content"]
    sources = json.loads(messages[1]["content"])
    assert [source["doc_id"] for source in sources] == ["note-new", "note-old"]
    assert sources[1] == {
        "doc_id": old.doc_id, "title": old.title, "created_at": old.created_at.isoformat(),
        "summary": old.summary[:600], "excerpt": old.body_markdown[:1400],
    }
    assert schema is weekly.WeeklySynthesisOutput
    assert options == {
        "tier": "strong",
        "run_id": result.run_id,
        "response_format": {"type": "json_object"},
    }

    doc = result.digest
    assert result.run_id.startswith("weekly-")
    suffix = result.run_id.removeprefix("weekly-")
    assert len(suffix) == 12
    assert doc.doc_id == f"weekly-2026w01-{suffix[:6]}"
    assert doc.doc_tier == DocumentTier.DIGEST
    assert doc.vault_path == f"digests/{doc.doc_id}.md"
    assert result.note_count == 2 and result.days == 7
    assert db.get_document_record(doc.doc_id) == doc
    markdown = (vault.vault_dir / doc.vault_path).read_text(encoding="utf-8")
    assert markdown == doc.body_markdown
    assert yaml.safe_load(markdown.split("---", 2)[1])["note_ids"] == ["note-new", "note-old"]
    assert "相关笔记：[[note-new]] · [[note-old]]" in markdown
    assert "invented-id" not in markdown and "invented-link" not in markdown
    assert all(section in markdown for section in ("跨笔记趋势", "行动建议", "来源索引"))
    assert result.indexed_vectors > 0
    assert embedder.embed.await_args.kwargs["run_id"] == result.run_id
    assert overview(db, settings.embed_model)["vector_coverage"] == 1.0
    run = db.get_pipeline_run(result.run_id)
    assert run["pipeline_type"] == "weekly" and run["status"] == "completed"
    assert run["finished_at"] is not None and run["error"] is None
    assert json.loads(run["stats_json"]) == {
        "days": 7, "note_count": 2, "doc_id": doc.doc_id, "indexed_vectors": result.indexed_vectors,
    }


@pytest.mark.parametrize("stage", ["synthesis", "indexing"])
async def test_weekly_records_failed_run_and_reraises(runtime, stage: str):
    db, vault, settings = runtime
    save_note(db, "note-new", NOW)
    router = weekly_router()
    embedder = SimpleNamespace(embed=AsyncMock())
    failure = RuntimeError(f"Weekly {stage} failed")

    def fail(*_args, run_id: str, **_kwargs) -> None:
        run = db.get_pipeline_run(run_id)
        assert run["pipeline_type"] == "weekly" and run["status"] == "running"
        assert run["finished_at"] is None
        raise failure

    call = router.complete_structured if stage == "synthesis" else embedder.embed
    call.side_effect = fail
    with pytest.raises(RuntimeError, match=str(failure)) as caught:
        await weekly.run_weekly_synthesis(
            db, vault, settings, now=NOW, days=3, router=router, embed_provider=embedder,
        )

    assert caught.value is failure
    run = db.get_pipeline_run(call.await_args.kwargs["run_id"])
    assert run["pipeline_type"] == "weekly" and run["status"] == "failed"
    assert run["finished_at"] is not None and run["error"] == str(failure)
    assert json.loads(run["stats_json"]) == {"days": 3, "note_count": 1}


@pytest.mark.parametrize(("note_count", "trim_summary"), [(20, False), (60, True)])
async def test_weekly_input_budget_preserves_all_sources(
    runtime, note_count: int, trim_summary: bool,
):
    db, vault, settings = runtime
    summary = '摘要 "引用" \\ 行\n' * 70
    excerpt = '正文\t"片段" \\ 换行\n' * 170
    notes = {
        f"note-{i}": save_note(db, f"note-{i}", NOW, summary=summary, body_markdown=excerpt)
        for i in range(note_count)
    }
    router = weekly_router()
    embedder = SimpleNamespace(
        embed=AsyncMock(side_effect=lambda texts, **_: [[1.0, 0.0] for _ in texts])
    )
    result = await weekly.run_weekly_synthesis(
        db, vault, settings, now=NOW, router=router, embed_provider=embedder,
    )

    (messages, _), _ = router.complete_structured.await_args
    content = messages[1]["content"]
    assert len(content) <= 24_000
    assert len(content) < note_count * (600 + 1400)
    sources = json.loads(content)
    assert len(sources) == result.note_count == note_count
    assert {source["doc_id"] for source in sources} == notes.keys()
    [summary_length] = {len(source["summary"]) for source in sources}
    [excerpt_length] = {len(source["excerpt"]) for source in sources}
    if trim_summary:
        assert 120 <= summary_length < 600 and excerpt_length == 0
    else:
        assert summary_length == 600 and 0 < excerpt_length < 1400
    for source in sources:
        note = notes[source["doc_id"]]
        assert source == {
            "doc_id": note.doc_id, "title": note.title, "created_at": note.created_at.isoformat(),
            "summary": summary[:summary_length], "excerpt": excerpt[:excerpt_length],
        }


def test_weekly_input_budget_preserves_minimum_summaries_when_over_budget(runtime):
    db, _, _ = runtime
    summary = '摘要 "引用" \\ 行\n' * 70
    excerpt = '正文\t"片段" \\ 换行\n' * 170
    notes = [
        save_note(db, f"note-{i}", NOW, summary=summary, body_markdown=excerpt)
        for i in range(120)
    ]

    content = weekly._build_source_payload(notes)

    assert len(content) > weekly._WEEKLY_INPUT_CHAR_BUDGET
    assert json.loads(content) == [
        {
            "doc_id": note.doc_id,
            "title": note.title,
            "created_at": note.created_at.isoformat(),
            "summary": summary[:weekly._MIN_SUMMARY_CHARS],
            "excerpt": "",
        }
        for note in notes
    ]


def test_weekly_cli_empty_then_publish_with_configured_embeddings_and_feishu(runtime, monkeypatch):
    from xclaw.llm import router as router_module

    db, vault, settings = runtime
    runner = CliRunner()
    empty = runner.invoke(app, ["weekly", "--push-feishu"])
    assert empty.exit_code == 0 and "No knowledge notes" in empty.output
    assert runner.invoke(app, ["weekly", "--days", "91"]).exit_code == 2
    save_note(db, "note-new", datetime.now(UTC))
    db.set_app_setting(FEISHU_DIGEST_CHAT_KEY, "bound-chat")
    monkeypatch.setenv("XCLAW_FEISHU_APP_ID", "offline")
    monkeypatch.setenv("XCLAW_FEISHU_APP_SECRET", "offline")

    @asynccontextmanager
    async def router(*_args):
        yield weekly_router()

    embedder = SimpleNamespace(
        embed=AsyncMock(side_effect=lambda texts, **_: [[1.0, 0.0] for _ in texts])
    )

    @asynccontextmanager
    async def embeddings(config, database):
        assert config.embed_model == settings.embed_model and database.db_path == db.db_path
        yield embedder

    messenger = PatchingMessenger()
    monkeypatch.setattr(router_module, "ModelRouter", router)
    monkeypatch.setattr(weekly, "configured_embeddings", embeddings)
    monkeypatch.setattr(feishu, "LarkAPIMessenger", lambda *_args, **_kw: messenger)

    result = runner.invoke(app, ["weekly", "--days", "3", "--push-feishu"])
    assert result.exit_code == 0, result.output
    assert "Weekly report sent to Feishu" in result.output
    assert len(list((vault.vault_dir / "digests").glob("weekly-*.md"))) == 1
    embedder.embed.assert_awaited_once()
    [(chat_id, card)] = messenger.cards
    assert chat_id == "bound-chat" and card["header"]["template"] == "indigo"
    assert card["header"]["title"]["content"] == "📊 游标恢复趋势"
    assert "过去 3 天 · 1 篇笔记" in card["elements"][0]["content"]


async def test_feishu_weekly_acknowledges_then_reports_empty_or_pushes(runtime):
    db, vault, settings = runtime
    settings.feishu_admin_open_ids = "admin"
    messenger = PatchingMessenger()
    router = weekly_router()
    service = feishu.FeishuBotService(db, settings, messenger, vault=vault, router=router)

    async def command(message_id, text, sender="admin"):
        return await service.handle_text_message(
            chat_id="requesting-chat",
            message_id=message_id,
            text=text,
            sender_open_id=sender,
        )

    assert await command("guest", "/weekly", "guest")
    assert messenger.texts[-1][1] == "该操作仅限管理员执行。"
    assert await command("invalid", "/weekly 0")
    assert "1–90" in messenger.texts[-1][1]
    assert await command("empty", "/weekly")
    assert messenger.texts[-1][1] == "正在汇总过去 7 天知识库笔记生成趋势周报，完成后自动推送..."
    await asyncio.gather(*service._background_tasks)
    assert "没有知识库笔记" in messenger.texts[-1][1]
    router.complete_structured.assert_not_awaited()

    save_note(db, "note-old", datetime.now(UTC))
    assert await command("report", "/weekly 14")
    assert "过去 14 天" in messenger.texts[-1][1] and not messenger.cards
    assert not await command("report", "/weekly 14")
    await asyncio.gather(*service._background_tasks)
    [(chat_id, card)] = messenger.cards
    assert chat_id == "requesting-chat" and card["header"]["title"]["content"].startswith("📊")
    assert "`note-old`" in card["elements"][0]["content"]


@pytest.mark.parametrize(
    ("data", "mime"),
    [
        (PNG, "image/png"),
        (b"\xff\xd8\xff\xe0", "image/jpeg"),
        (b"RIFF\x04\x00\x00\x00WEBP", "image/webp"),
        (b"GIF87a", "image/gif"),
        (b"GIF89a", "image/gif"),
    ],
)
def test_image_signatures(data, mime):
    assert detect_image_mime(data) == mime


@pytest.mark.parametrize("data", [b"", b"%PDF", b"RIFFxxxxWAVE", b"\x89PNG"])
def test_detect_image_mime_rejects_invalid_signatures(data):
    with pytest.raises(ValueError, match="Unsupported or invalid image format"):
        detect_image_mime(data)


def _image_bytes(format, size, *, mode="RGB", color="red", **options):
    with Image.new(mode, size, color) as image:
        output = BytesIO()
        image.save(output, format, **options)
        return output.getvalue()


@pytest.mark.parametrize(
    ("format", "size", "expected_size"),
    [("PNG", (2400, 1200), (1600, 800)), ("WEBP", (32, 32), (32, 32))],
)
def test_prepare_image_for_vision_converts_to_jpeg_on_white(format, size, expected_size):
    data = _image_bytes(format, size, mode="RGBA", color=(255, 0, 0, 0))
    encoded, mime, resized = prepare_image_for_vision(data)
    assert (mime, resized) == ("image/jpeg", True)
    with Image.open(BytesIO(encoded)) as image:
        assert image.size == expected_size
        assert image.mode == "RGB"
        assert image.getpixel((0, 0)) == (255, 255, 255)


def test_prepare_image_for_vision_preserves_small_png_and_falls_back_if_pillow_fails():
    data = _image_bytes("PNG", (32, 32))
    assert prepare_image_for_vision(data) == (data, "image/png", False)
    assert prepare_image_for_vision(PNG) == (PNG, "image/png", False)


def test_prepare_image_for_vision_falls_back_without_pillow(monkeypatch):
    data = _image_bytes("WEBP", (32, 32))
    monkeypatch.setitem(sys.modules, "PIL", None)
    assert prepare_image_for_vision(data) == (data, "image/webp", False)


def test_prepare_image_for_vision_preserves_small_animations_and_downscales_large_ones():
    with Image.new("RGB", (32, 16), "blue") as next_frame:
        data = _image_bytes("GIF", (32, 16), save_all=True, append_images=[next_frame])
    with Image.open(BytesIO(data)) as image:
        assert image.n_frames == 2
    assert prepare_image_for_vision(data) == (data, "image/gif", False)
    encoded, mime, resized = prepare_image_for_vision(data, max_edge=16)
    assert (mime, resized) == ("image/jpeg", True)
    with Image.open(BytesIO(encoded)) as image:
        assert image.size == (16, 8)
        assert image.getpixel((0, 0))[0] > 250


def test_vision_timeout_defaults_to_120_seconds(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("XCLAW_VISION_TIMEOUT_SECONDS", raising=False)
    assert Settings().vision_timeout_seconds == 120.0


async def test_analyze_image_rejects_missing_key_oversized_and_invalid(runtime):
    _, _, settings = runtime
    create = AsyncMock()
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    with pytest.raises(ValueError, match="未配置 XCLAW_VISION_API_KEY"):
        await analyze_image(PNG, prompt="describe", settings=settings, client=client)
    settings.vision_api_key = "offline"
    with pytest.raises(ValueError, match="5 MiB"):
        await analyze_image(
            PNG.ljust(_MAX_IMAGE_BYTES + 1, b"0"),
            prompt="describe",
            settings=settings,
            client=client,
        )
    with pytest.raises(ValueError, match="Unsupported or invalid image format"):
        await analyze_image(b"bad", prompt="describe", settings=settings, client=client)
    create.assert_not_awaited()


@pytest.mark.parametrize(("kwargs", "edge"), [({}, 1600), ({"max_edge": 2048}, 2048)])
async def test_analyze_image_respects_max_edge(runtime, kwargs, edge):
    _, _, settings = runtime
    settings.vision_api_key = "offline"
    output = BytesIO()
    with Image.new("RGB", (2200, 1100), "white") as image:
        image.save(output, format="PNG")
    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="text"))])
    create = AsyncMock(return_value=response)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    assert await analyze_image(
        output.getvalue(), prompt="describe", settings=settings, client=client, **kwargs,
    ) == "text"
    _, image_content = create.call_args.kwargs["messages"][0]["content"]
    encoded = image_content["image_url"]["url"].split(",", 1)[1]
    with Image.open(BytesIO(b64decode(encoded))) as resized:
        assert resized.size == (edge, edge // 2)


@pytest.mark.parametrize(
    ("timeout_seconds", "expected_timeout"),
    [
        (60.0, httpx.Timeout(connect=10.0, read=25.0, write=20.0, pool=10.0)),
        (12.0, httpx.Timeout(connect=10.0, read=12.0, write=20.0, pool=10.0)),
        (5.0, httpx.Timeout(5.0)),
    ],
)
async def test_analyze_image_multimodal_payload_usage_and_error_traces(
    runtime, monkeypatch, timeout_seconds, expected_timeout,
):
    db, _, settings = runtime
    settings.vision_api_key = " offline "
    settings.vision_timeout_seconds = timeout_seconds
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="  这是一个流程图。\n"))],
        usage=SimpleNamespace(prompt_tokens=17, completion_tokens=9),
    )
    create = AsyncMock(side_effect=[response, RuntimeError("provider failure")])
    calls = []

    @asynccontextmanager
    async def make_client(**options):
        calls.append(options)
        try:
            yield SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        finally:
            calls.append("closed")

    monkeypatch.setattr(openai, "AsyncOpenAI", make_client)
    result = await analyze_image(
        PNG, prompt="解释图中关系", settings=settings, db=db, run_id="vision-1"
    )
    assert result == "这是一个流程图。"
    assert calls == [
        {
            "api_key": "offline",
            "base_url": settings.vision_base_url,
            "timeout": expected_timeout,
            "max_retries": 0,
        },
        "closed",
    ]
    create.assert_awaited_once_with(
        model=settings.vision_model,
        max_tokens=1000,
        stream=True,
        stream_options={"include_usage": True},
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "解释图中关系"},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:image/png;base64,{b64encode(PNG).decode('ascii')}",
                        },
                    },
                ],
            }
        ],
    )
    with pytest.raises(RuntimeError, match="provider failure"):
        await analyze_image(PNG, prompt="retry", settings=settings, db=db, run_id="vision-2")
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT run_id, span_name, model, status, prompt_tokens, completion_tokens, meta_json "
            "FROM traces ORDER BY id"
        ).fetchall()
    assert [tuple(row)[:6] for row in rows] == [
        ("vision-1", "llm.vision", settings.vision_model, "ok", 17, 9),
        ("vision-2", "llm.vision", settings.vision_model, "error", 0, 0),
    ]
    assert json.loads(rows[0]["meta_json"]) == {
        "mime": "image/png",
        "original_bytes": len(PNG),
        "bytes": len(PNG),
        "resized": False,
        "streamed": False,
        "ttft_ms": None,
        "usage_reported": True,
        "error_type": None,
    }
    failed_metadata = json.loads(rows[1]["meta_json"])
    assert failed_metadata["usage_reported"] is False
    assert failed_metadata["error_type"] == "RuntimeError"
    assert create.await_count == 2
    assert calls[-1] == "closed"


def _vision_client(create):
    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


def _vision_chunk(content=None, *, usage=None):
    choices = [SimpleNamespace(delta=SimpleNamespace(content=content))] if not usage else []
    return SimpleNamespace(choices=choices, usage=usage)


class VisionStream:
    def __init__(self, *chunks):
        self.chunks = chunks
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_error):
        self.closed = True

    async def __aiter__(self):
        for chunk in self.chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk


@pytest.mark.parametrize(
    "error_type", [openai.APITimeoutError, openai.APIConnectionError, TimeoutError],
)
async def test_analyze_image_retries_before_text_and_reports_stream_usage(runtime, error_type):
    db, _, settings = runtime
    settings.vision_api_key = "offline"
    error = (
        error_type()
        if error_type is TimeoutError
        else error_type(request=httpx.Request("POST", settings.vision_base_url))
    )
    first = VisionStream(_vision_chunk(), error)
    usage = SimpleNamespace(prompt_tokens=41, completion_tokens=12)
    second = VisionStream(_vision_chunk(" 图中"), _vision_chunk("有两个服务。 "), _vision_chunk(
        usage=usage,
    ))
    create = AsyncMock(side_effect=[first, second])
    previews = []

    def on_partial(partial):
        previews.append(partial)
        raise RuntimeError("preview unavailable")

    data = _image_bytes("WEBP", (32, 32))
    assert await analyze_image(
        data, prompt="describe", settings=settings, db=db, client=_vision_client(create),
        on_partial=on_partial, max_tokens=300,
    ) == "图中有两个服务。"
    assert previews == [" 图中", " 图中有两个服务。 "]
    assert first.closed and second.closed
    assert create.await_count == 2
    assert create.await_args_list[0] == create.await_args_list[1]
    assert create.await_args.kwargs["max_tokens"] == 300
    image_url = create.await_args.kwargs["messages"][0]["content"][1]["image_url"]["url"]
    assert image_url.startswith("data:image/jpeg;base64,")
    with db.connect() as conn:
        row, = conn.execute(
            "SELECT status, prompt_tokens, completion_tokens, meta_json FROM traces"
        ).fetchall()
    assert tuple(row)[:3] == ("ok", 41, 12)
    metadata = json.loads(row["meta_json"])
    assert metadata == {
        "mime": "image/jpeg",
        "original_bytes": len(data),
        "bytes": len(prepare_image_for_vision(data)[0]),
        "resized": True,
        "streamed": True,
        "ttft_ms": metadata["ttft_ms"],
        "usage_reported": True,
        "error_type": None,
    }
    assert isinstance(metadata["ttft_ms"], (float, int)) and metadata["ttft_ms"] >= 0


async def test_analyze_image_never_retries_after_text(runtime):
    db, _, settings = runtime
    settings.vision_api_key = "offline"
    response = VisionStream(_vision_chunk("partial"), TimeoutError("stream stalled"))
    create = AsyncMock(return_value=response)
    previews = []
    with pytest.raises(TimeoutError, match="stream stalled"):
        await analyze_image(
            PNG, prompt="describe", settings=settings, db=db, client=_vision_client(create),
            on_partial=previews.append,
        )
    assert response.closed
    assert previews == ["partial"]
    create.assert_awaited_once()
    with db.connect() as conn:
        row = conn.execute("SELECT status, meta_json FROM traces").fetchone()
    assert row["status"] == "error"
    metadata = json.loads(row["meta_json"])
    assert metadata["ttft_ms"] is not None
    assert metadata["error_type"] == "TimeoutError"


async def test_analyze_image_records_cancellation_as_interrupted(runtime):
    db, _, settings = runtime
    settings.vision_api_key = "offline"
    create = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await analyze_image(
            PNG, prompt="describe", settings=settings, db=db, client=_vision_client(create),
        )
    create.assert_awaited_once()
    with db.connect() as conn:
        row = conn.execute("SELECT span_name, status, meta_json FROM traces").fetchone()
    assert row["span_name"] == "llm.vision"
    assert row["status"] == "interrupted"
    assert json.loads(row["meta_json"])["error_type"] is None


async def test_analyze_image_does_not_retry_sdk_stream_read_timeout_after_text(runtime):
    _, _, settings = runtime
    settings.vision_api_key = "offline"

    class StalledSSE(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            chunk = {"choices": [{"delta": {"content": "partial"}, "index": 0}]}
            yield f"data: {json.dumps(chunk)}\n\n".encode()
            raise httpx.ReadTimeout("stream stalled")

        async def aclose(self):
            self.closed = True

    stream = StalledSSE()
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)

    transport = httpx.MockTransport(respond)
    previews = []
    async with openai.AsyncOpenAI(
        api_key=settings.vision_api_key, base_url=settings.vision_base_url, max_retries=0,
        http_client=httpx.AsyncClient(transport=transport),
    ) as client:
        with pytest.raises((openai.APITimeoutError, TimeoutError)) as error:
            await analyze_image(
                PNG, prompt="describe", settings=settings, client=client,
                on_partial=previews.append,
            )
    assert len(requests) == 1
    assert isinstance(error.value.__cause__, httpx.ReadTimeout)
    assert requests[0]["stream"] is True
    assert previews == ["partial"]
    assert stream.closed


async def test_analyze_image_bounds_attempts_even_when_provider_never_returns(runtime):
    _, _, settings = runtime
    settings.vision_api_key = "offline"
    settings.vision_timeout_seconds = 0.01

    async def stall(**_kwargs):
        await asyncio.Event().wait()

    create = AsyncMock(side_effect=stall)
    analysis = analyze_image(
        PNG, prompt="describe", settings=settings, client=_vision_client(create),
    )
    async with asyncio.timeout(1):
        with pytest.raises(TimeoutError):
            await analysis
    assert create.await_count == 2


class ImageMessenger(PatchingMessenger):
    def __init__(self, *, fail_patch=False, expect_placeholder=True):
        super().__init__()
        self.downloads = []
        self.fail_patch = fail_patch
        self.expect_placeholder = expect_placeholder

    def download_message_resource(self, message_id, image_key, *, resource_type, max_bytes):
        if self.expect_placeholder:
            assert self.replies[-1][0] == message_id
            assert "正在下载并解析图片..." in self.replies[-1][1]["elements"][0]["content"]
        self.downloads.append((message_id, image_key, resource_type, max_bytes))
        return PNG

    def patch_card(self, message_id, card):
        if self.fail_patch:
            raise RuntimeError("card was deleted")
        super().patch_card(message_id, card)


@pytest.mark.parametrize(
    ("error_type", "expected_text"),
    [
        (ValueError, "暂时无法分析这张图片，请确认格式和大小后重试。"),
        (TimeoutError, "图片解析超时，视觉模型服务当前响应较慢，请稍后重试或发送更小的截图。"),
        (
            openai.APITimeoutError,
            "图片解析超时，视觉模型服务当前响应较慢，请稍后重试或发送更小的截图。",
        ),
    ],
)
async def test_feishu_failed_image_analysis_replaces_placeholder_without_saving(
    runtime,
    monkeypatch,
    error_type,
    expected_text,
):
    db, vault, settings = runtime
    settings.vision_api_key = "offline"
    messenger = ImageMessenger()
    service = feishu.FeishuBotService(db, settings, messenger, vault=vault)
    error = (
        error_type(request=httpx.Request("POST", settings.vision_base_url))
        if error_type is openai.APITimeoutError
        else error_type()
    )
    monkeypatch.setattr(core, "analyze_image", AsyncMock(side_effect=error))

    assert await service.handle_image_message(
        chat_id="chat",
        message_id="om_invalid",
        image_key="img",
    )
    [(message_id, card)] = messenger.patches
    assert message_id == "om_placeholder"
    assert card["elements"][0]["content"] == expected_text
    assert not db.list_recent_chat_messages("chat")


@pytest.mark.parametrize("fail_preview", [False, True])
async def test_feishu_stream_preview_is_drained_before_final_card(
    runtime, monkeypatch, caplog, fail_preview,
):
    db, vault, settings = runtime
    settings.vision_api_key = "offline"
    messenger = ImageMessenger()
    service = feishu.FeishuBotService(db, settings, messenger, vault=vault)
    loop = asyncio.get_running_loop()
    preview_started = asyncio.Event()
    release_preview = Event()
    model_finished = asyncio.Event()
    patch_attempts = []
    patch_card = messenger.patch_card
    preview = "图" * 40
    answer = "完整分析结果。"

    def patch(message_id, card):
        content = card["elements"][0]["content"]
        patch_attempts.append(content)
        if content.endswith(" ▌"):
            loop.call_soon_threadsafe(preview_started.set)
            assert release_preview.wait(timeout=5)
            if fail_preview:
                raise RuntimeError("preview unavailable")
        patch_card(message_id, card)

    async def analyze(*_args, on_partial, **_kwargs):
        on_partial(preview[:-1])
        on_partial(preview)
        await preview_started.wait()
        on_partial(preview * 3)
        model_finished.set()
        return answer

    monkeypatch.setattr(messenger, "patch_card", patch)
    monkeypatch.setattr(core, "analyze_image", analyze)
    with caplog.at_level("DEBUG", logger=core.__name__):
        handler = asyncio.create_task(service.handle_image_message(
            chat_id="chat", message_id="om_stream", image_key="img",
        ))
        try:
            await asyncio.wait_for(model_finished.wait(), timeout=5)
            assert patch_attempts == [preview + " ▌"]
            assert not handler.done()
        finally:
            release_preview.set()
            assert await asyncio.wait_for(handler, timeout=5)

    assert patch_attempts == [preview + " ▌", answer]
    assert len(messenger.replies) == 1
    assert all(message_id == "om_placeholder" for message_id, _ in messenger.patches)
    assert all(card["config"]["update_multi"] for _, card in messenger.patches)
    if fail_preview:
        assert "Could not update Feishu image preview" in caplog.text
    else:
        assert messenger.patches[0][1] == feishu.build_thinking_card(preview + " ▌")
    assert messenger.patches[-1][1]["elements"][0]["content"] == answer
    assert db.list_recent_chat_messages("chat")[-1]["content"] == answer


async def test_feishu_image_disabled_and_deduplicated(runtime):
    db, vault, settings = runtime
    messenger = ImageMessenger(expect_placeholder=False)
    service = feishu.FeishuBotService(db, settings, messenger, vault=vault)
    args = {"chat_id": "chat", "message_id": "om_disabled", "image_key": "img"}
    assert await service.handle_image_message(**args)
    assert not await service.handle_image_message(**args)
    assert messenger.texts == [
        ("om_disabled", "图片理解尚未启用，请配置 XCLAW_VISION_API_KEY 后使用。"),
    ]
    assert not messenger.replies
    assert messenger.downloads == [("om_disabled", "img", "image", MAX_IMAGE_EDIT_BYTES)]
    assert service._load_chat_latest_image("chat") == PNG
    assert db.list_recent_chat_messages("chat") == []


@pytest.mark.parametrize("fail_patch", [False, True])
async def test_feishu_image_replaces_thinking_card_and_persists_turn(
    runtime,
    monkeypatch,
    fail_patch,
):
    db, vault, settings = runtime
    settings.vision_api_key = "offline"
    settings.feishu_reply_prefix = "测试前缀"
    messenger = ImageMessenger(fail_patch=fail_patch)
    service = feishu.FeishuBotService(db, settings, messenger, vault=vault)
    analyze = AsyncMock(return_value="图中包含两个服务。")
    monkeypatch.setattr(core, "analyze_image", analyze)

    args = {"chat_id": "chat", "message_id": "om_image", "image_key": "img"}
    assert await service.handle_image_message(**args)
    assert not await service.handle_image_message(**args)
    assert messenger.downloads == [("om_image", "img", "image", MAX_IMAGE_EDIT_BYTES)]
    assert analyze.await_args.args == (PNG,)
    assert all(term in analyze.await_args.kwargs["prompt"] for term in ("架构图", "报错", "数据"))
    assert analyze.await_args.kwargs["db"] is db
    assert db.list_recent_chat_messages("chat") == [
        {"role": "user", "content": "[图片] 分析这张图片"},
        {"role": "assistant", "content": "图中包含两个服务。"},
    ]
    message_id, card = messenger.replies[-1] if fail_patch else messenger.patches[-1]
    assert message_id == ("om_image" if fail_patch else "om_placeholder")
    assert [element["content"] for element in card["elements"]] == [
        "测试前缀",
        "图中包含两个服务。",
    ]


def test_feishu_websocket_dispatches_post_with_first_image_and_text(runtime, monkeypatch):
    db, vault, settings = runtime
    settings.feishu_transport = "sdk"
    settings.feishu_app_id = "offline"
    settings.feishu_app_secret = "offline"
    settings.vision_api_key = "offline"
    messenger = ImageMessenger()
    analyze = AsyncMock(return_value="第一张是架构图。")
    monkeypatch.setattr(feishu, "LarkAPIMessenger", lambda *_a, **_kw: messenger)
    monkeypatch.setattr(core, "analyze_image", analyze)

    async def load_sdk():
        return pytest.importorskip("lark_oapi.ws.client")

    sdk_ws = asyncio.run(load_sdk())

    def start(client):
        async def dispatch():
            payload = {
                "schema": "2.0",
                "header": {"event_type": "im.message.receive_v1", "event_id": "post"},
                "event": {
                    "sender": {"sender_id": {"open_id": "sender"}},
                    "message": {
                        "message_type": "post",
                        "message_id": "om_post",
                        "chat_id": "post-chat",
                        "content": json.dumps(
                            {
                                "zh_cn": {
                                    "content": [
                                        [{"tag": "text", "text": "请解释图中关系"}],
                                        [{"tag": "img", "image_key": "img_first"}],
                                        [{"tag": "img", "image_key": "img_second"}],
                                        [{"tag": "text", "text": "重点看网关"}],
                                    ]
                                }
                            }
                        ),
                    },
                },
            }
            client._event_handler._do_without_validation(json.dumps(payload).encode())
            async with asyncio.timeout(2):
                while not db.list_recent_chat_messages("post-chat"):
                    await asyncio.sleep(0.001)

        sdk_ws.loop.run_until_complete(dispatch())

    monkeypatch.setattr(sdk_ws.Client, "start", start)
    monkeypatch.setattr(sdk_ws.Client, "_disconnect", AsyncMock())
    feishu.run_feishu_server(settings, db, vault)
    assert messenger.downloads == [("om_post", "img_first", "image", MAX_IMAGE_EDIT_BYTES)]
    assert analyze.await_args.kwargs["prompt"] == "请解释图中关系\n重点看网关"
    assert db.list_recent_chat_messages("post-chat")[0]["content"] == (
        "[图片] 请解释图中关系\n重点看网关"
    )


def git(directory, *args):
    return subprocess.run(
        ["git", "-C", str(directory), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_sync_vault_isolated_init_ignore_and_dry_run(tmp_path, monkeypatch):
    git(tmp_path, "init", "-b", "parent")
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / ".gitignore").write_text("local-only.txt", encoding="utf-8")
    (vault / "local-only.txt").touch()
    (vault / ".DS_Store").touch()
    (vault / ".obsidian").mkdir()
    (vault / ".obsidian" / "workspace.json").touch()
    (vault / ".obsidian" / "workspace-mobile.json").touch()
    (vault / "first.md").touch()
    monkeypatch.setenv("GIT_DIR", str(tmp_path / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path))
    preview = sync_vault_git(vault, branch="vault-notes", dry_run=True)
    assert preview.initialized and preview.dry_run and not preview.committed and not preview.pushed
    assert preview.changed_files == 2 and preview.commit_sha == ""
    monkeypatch.delenv("GIT_DIR")
    monkeypatch.delenv("GIT_WORK_TREE")
    assert git(vault, "symbolic-ref", "--short", "HEAD") == "vault-notes"
    assert git(tmp_path, "symbolic-ref", "--short", "HEAD") == "parent"
    assert git(tmp_path, "ls-files") == ""
    assert (vault / ".gitignore").read_text() == (
        "local-only.txt\n.DS_Store\n.obsidian/workspace*.json\n"
    )


def test_sync_vault_pushes_to_local_remote_and_rebases_when_remote_is_ahead(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    remote = tmp_path / "remote.git"
    remote.mkdir()
    git(remote, "init", "--bare", "-b", "main")
    (vault / "base.md").write_text("base", encoding="utf-8")
    first = sync_vault_git(vault, remote_url=str(remote))
    assert first.initialized and first.committed and first.pushed and first.changed_files == 2
    assert git(remote, "rev-parse", "main") == first.commit_sha
    assert git(vault, "log", "-1", "--format=%an <%ae>") == "Xclaw Bot <xclaw@local>"
    assert "chore(vault): sync 2 file(s)" in git(vault, "log", "-1", "--format=%s")
    assert git(vault, "ls-files").splitlines() == [".gitignore", "base.md"]

    clean = sync_vault_git(vault, remote_url=str(remote))
    assert not clean.initialized and not clean.committed and clean.changed_files == 0
    assert clean.commit_sha == first.commit_sha

    peer = tmp_path / "peer"
    git(tmp_path, "clone", str(remote), str(peer))
    (peer / "peer.md").write_text("remote edit", encoding="utf-8")
    git(peer, "add", "peer.md")
    git(peer, "-c", "user.name=Peer", "-c", "user.email=peer@local", "commit", "-m", "Remote edit")
    git(peer, "push")
    peer_sha = git(peer, "rev-parse", "HEAD")

    (vault / "local.md").write_text("local edit", encoding="utf-8")
    merged = sync_vault_git(vault, remote_url=str(remote))
    assert merged.committed and merged.pushed and merged.changed_files == 1
    assert git(vault, "rev-parse", "HEAD^") == peer_sha
    assert git(remote, "rev-parse", "main") == merged.commit_sha
    assert (vault / "peer.md").read_text() == "remote edit"
    assert git(remote, "show", "main:local.md") == "local edit"
    assert git(vault, "status", "--porcelain") == ""


def test_sync_vault_masks_credentials_and_cli_uses_settings_with_overrides(runtime, monkeypatch):
    _, vault, _ = runtime
    url = "https://user:private-token@example.test/notes.git"
    preview = sync_vault_git(vault.vault_dir, remote_url=url, dry_run=True)
    assert preview.remote == "https://example.test/notes.git"
    assert "private-token" not in repr(preview)
    assert git(vault.vault_dir, "remote") == ""

    monkeypatch.setenv("XCLAW_VAULT_GIT_REMOTE", url)
    monkeypatch.setenv("XCLAW_VAULT_GIT_BRANCH", "configured")
    result = CliRunner().invoke(app, ["sync-vault", "--dry-run"])
    assert result.exit_code == 0 and "Dry run: 1 changed file(s)." in result.output
    monkeypatch.setenv("XCLAW_VAULT_GIT_REMOTE", "bad-remote")
    result = CliRunner().invoke(app, ["sync-vault", "--remote", "", "--branch", "archive"])
    assert result.exit_code == 0, result.output
    assert "Committed 1 file(s)" in result.output
    assert git(vault.vault_dir, "branch", "--show-current") == "archive"


def test_sync_vault_conflicting_rebase_preserves_commit_and_aborts_rebase(tmp_path):
    vault = tmp_path / "vault"
    remote = tmp_path / "remote.git"
    peer = tmp_path / "peer"
    vault.mkdir()
    remote.mkdir()
    git(remote, "init", "--bare", "-b", "main")
    note = vault / "shared.md"
    note.write_text("common parent\n", encoding="utf-8")
    first = sync_vault_git(vault, remote_url=str(remote))

    git(tmp_path, "clone", str(remote), str(peer))
    (peer / note.name).write_text("peer change\n", encoding="utf-8")
    git(peer, "-c", "user.name=Peer", "-c", "user.email=peer@local", "commit", "-am", "Peer edit")
    git(peer, "push")
    upstream = git(remote, "rev-parse", "main")

    note.write_text("vault change\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Vault Git pull failed"):
        sync_vault_git(vault, remote_url=str(remote))

    assert git(vault, "status", "--porcelain") == ""
    assert git(vault, "branch", "--show-current") == "main"
    assert git(vault, "show", "HEAD:shared.md") == "vault change"
    assert git(vault, "rev-parse", "HEAD^") == first.commit_sha
    assert git(remote, "rev-parse", "main") == upstream


def test_sync_vault_rejects_missing_vault_and_external_git_metadata(tmp_path):
    with pytest.raises(ValueError, match="Vault directory does not exist"):
        sync_vault_git(tmp_path / "missing")
    git(tmp_path, "init", "-b", "main")
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / ".git").write_text(f"gitdir: {tmp_path / '.git'}\n")
    with pytest.raises(ValueError, match="independent"):
        sync_vault_git(vault)
    assert not (vault / ".gitignore").exists()

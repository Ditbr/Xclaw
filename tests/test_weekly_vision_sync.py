"""Offline integration coverage for weekly reports, vision, and vault Git sync."""

import asyncio
import json
import subprocess
from base64 import b64encode
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from test_feishu import PatchingMessenger
from typer.testing import CliRunner

from xclaw.channels import feishu
from xclaw.cli import app
from xclaw.config import FEISHU_DIGEST_CHAT_KEY, Settings
from xclaw.llm.vision import _MAX_IMAGE_BYTES, analyze_image, detect_image_mime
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


def save_note(db, doc_id, created_at, tier=DocumentTier.NOTE):
    doc = DocumentRecord(
        doc_id=doc_id,
        doc_tier=tier,
        title=f"Replay {doc_id}",
        source_type="rss",
        source_url="https://example.test/",
        summary="Replay offsets",
        body_markdown="Replay details",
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


@pytest.mark.parametrize("days", [0, 91])
async def test_weekly_rejects_invalid_window(runtime, days):
    with pytest.raises(ValueError, match="between 1 and 90"):
        await weekly.run_weekly_synthesis(*runtime, days=days)


async def test_weekly_clusters_recent_notes_and_indexes_digest(runtime):
    db, vault, settings = runtime
    old = save_note(db, "note-old", NOW - timedelta(days=7))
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
    assert [note["doc_id"] for note in json.loads(messages[1]["content"])] == [
        "note-new",
        "note-old",
    ]
    assert schema is weekly.WeeklySynthesisOutput
    assert options == {
        "tier": "strong",
        "run_id": result.run_id,
        "response_format": {"type": "json_object"},
    }

    doc = result.digest
    assert doc.doc_id == f"weekly-2026w01-{result.run_id[:6]}"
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


async def test_analyze_image_multimodal_payload_usage_and_error_traces(runtime, monkeypatch):
    import openai

    db, _, settings = runtime
    settings.vision_api_key = " offline "
    settings.vision_timeout_seconds = 12.0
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
            "timeout": 12.0,
        },
        "closed",
    ]
    create.assert_awaited_once_with(
        model=settings.vision_model,
        max_tokens=1500,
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
        "bytes": len(PNG),
        "usage_reported": True,
    }
    assert calls[-1] == "closed"


class ImageMessenger(PatchingMessenger):
    def __init__(self, *, fail_patch=False):
        super().__init__()
        self.downloads = []
        self.fail_patch = fail_patch

    def download_message_resource(self, message_id, image_key, *, resource_type, max_bytes):
        assert self.replies[-1][0] == message_id
        assert "正在下载并解析图片..." in self.replies[-1][1]["elements"][0]["content"]
        self.downloads.append((message_id, image_key, resource_type, max_bytes))
        return PNG

    def patch_card(self, message_id, card):
        if self.fail_patch:
            raise RuntimeError("card was deleted")
        super().patch_card(message_id, card)


async def test_feishu_failed_image_analysis_replaces_placeholder_without_saving(
    runtime,
    monkeypatch,
):
    db, vault, settings = runtime
    settings.vision_api_key = "offline"
    messenger = ImageMessenger()
    service = feishu.FeishuBotService(db, settings, messenger, vault=vault)
    monkeypatch.setattr(feishu, "analyze_image", AsyncMock(side_effect=ValueError("Invalid image")))

    assert await service.handle_image_message(
        chat_id="chat",
        message_id="om_invalid",
        image_key="img",
    )
    [(message_id, card)] = messenger.patches
    assert message_id == "om_placeholder"
    assert "暂时无法分析这张图片" in card["elements"][0]["content"]
    assert not db.list_recent_chat_messages("chat")


async def test_feishu_image_disabled_and_deduplicated(runtime):
    db, vault, settings = runtime
    messenger = ImageMessenger()
    service = feishu.FeishuBotService(db, settings, messenger, vault=vault)
    args = {"chat_id": "chat", "message_id": "om_disabled", "image_key": "img"}
    assert await service.handle_image_message(**args)
    assert not await service.handle_image_message(**args)
    assert messenger.texts == [
        ("om_disabled", "图片理解尚未启用，请配置 XCLAW_VISION_API_KEY 后使用。"),
    ]
    assert not messenger.replies and not messenger.downloads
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
    monkeypatch.setattr(feishu, "analyze_image", analyze)

    args = {"chat_id": "chat", "message_id": "om_image", "image_key": "img"}
    assert await service.handle_image_message(**args)
    assert not await service.handle_image_message(**args)
    assert messenger.downloads == [("om_image", "img", "image", _MAX_IMAGE_BYTES)]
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
    settings.feishu_app_id = "offline"
    settings.feishu_app_secret = "offline"
    settings.vision_api_key = "offline"
    messenger = ImageMessenger()
    analyze = AsyncMock(return_value="第一张是架构图。")
    monkeypatch.setattr(feishu, "LarkAPIMessenger", lambda *_a, **_kw: messenger)
    monkeypatch.setattr(feishu, "analyze_image", analyze)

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
    assert messenger.downloads == [("om_post", "img_first", "image", _MAX_IMAGE_BYTES)]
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

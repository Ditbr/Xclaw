"""Smoke tests for the Xclaw CLI commands."""

from __future__ import annotations

import subprocess
import tarfile
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from xclaw.cli import app

runner = CliRunner()


def test_cli_ingests_local_office_and_still_dispatches_urls(tmp_path, monkeypatch):
    from test_ingest_web import SynthesisRouter
    from test_office_ingest import make_docx

    from xclaw.llm import router as llm_router
    from xclaw.pipeline import ingest

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XCLAW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XCLAW_VAULT_DIR", str(tmp_path / "vault"))
    monkeypatch.setenv("XCLAW_EMBED_API_KEY", "")
    document = tmp_path / "local report.docx"
    document.write_bytes(make_docx())
    router = SynthesisRouter()

    @asynccontextmanager
    async def model_router(settings, db):
        yield router

    monkeypatch.setattr(llm_router, "ModelRouter", model_router)
    local = runner.invoke(app, ["ingest", document.name])
    assert local.exit_code == 0, local.output
    assert "Archived [" in local.output
    [request] = router.requests
    assert request["representative"]["title"] == "归档 & 检查点"

    async def archive_url(url, **kwargs):
        [raw] = kwargs["db"].list_raw_items()
        doc = kwargs["db"].find_note_by_url(raw["url"])
        return ingest.IngestResult(doc, True, 0)

    url_ingest = AsyncMock(side_effect=archive_url)
    monkeypatch.setattr(ingest, "ingest_url", url_ingest)
    remote = runner.invoke(app, ["ingest", "https://example.test/guide"])
    assert remote.exit_code == 0, remote.output
    assert "Already archived [" in remote.output
    url_ingest.assert_awaited_once()
    assert url_ingest.call_args.args == ("https://example.test/guide",)


def test_cli_init_and_status(tmp_path: Path, monkeypatch) -> None:
    sources_yaml = tmp_path / "sources.yaml"
    sources_yaml.write_text(
        "sources:\n"
        "  - id: rss-demo\n"
        "    name: Demo RSS\n"
        "    type: rss\n"
        "    enabled: true\n"
        "    params:\n"
        "      url: https://example.com/feed.xml\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("XCLAW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XCLAW_VAULT_DIR", str(tmp_path / "vault"))
    monkeypatch.setenv("XCLAW_SOURCES_CONFIG", str(sources_yaml))

    init_res = runner.invoke(app, ["init"])
    assert init_res.exit_code == 0, init_res.output
    assert "Initialized Xclaw" in init_res.output

    status_res = runner.invoke(app, ["status"])
    assert status_res.exit_code == 0, status_res.output
    assert "rss-demo" in status_res.output


def test_cli_backup(tmp_path: Path, monkeypatch) -> None:
    from xclaw.storage.db import Database

    data_dir = tmp_path / "data"
    monkeypatch.setenv("XCLAW_DATA_DIR", str(data_dir))
    monkeypatch.setenv("XCLAW_VAULT_DIR", str(tmp_path / "vault"))
    Database(data_dir / "xclaw.db").init_schema()

    result = runner.invoke(app, ["backup"])
    assert result.exit_code == 0, result.output
    [archive] = (data_dir / "backups").glob("xclaw-backup-*.tar.gz")
    assert str(archive) in result.output
    assert "Database size:" in result.output
    assert "Vault files: 0" in result.output
    assert "Pruned archives: 0" in result.output

    output = tmp_path / "custom"
    for _ in range(2):
        result = runner.invoke(app, ["backup", "--output-dir", str(output), "--keep", "1"])
        assert result.exit_code == 0, result.output
    assert len(list(output.glob("xclaw-backup-*.tar.gz"))) == 1
    assert "Pruned archives: 1" in result.output

    invalid = runner.invoke(app, ["backup", "--keep", "0"])
    assert invalid.exit_code == 2
    assert "Invalid value for '--keep'" in invalid.output


def test_cli_backup_prunes_before_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from xclaw.storage.db import Database

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XCLAW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XCLAW_VAULT_DIR", str(tmp_path / "vault"))
    monkeypatch.setenv("XCLAW_CHECKPOINT_RETENTION_DAYS", "2")
    monkeypatch.setenv("XCLAW_TRACE_RETENTION_DAYS", "3")
    db = Database(tmp_path / "data" / "xclaw.db")
    db.init_schema()
    db.record_pipeline_run("expired", "digest", "completed", initial_checkpoint=("collect", {}))
    with db.connect() as conn:
        stamp = (datetime.now(UTC) - timedelta(days=4)).isoformat()
        conn.execute("UPDATE checkpoints SET created_at = ?", (stamp,))
        conn.execute("INSERT INTO traces (span_name, created_at) VALUES ('expired', ?)", (stamp,))

    untouched = runner.invoke(app, ["backup", "--no-prune"])
    assert untouched.exit_code == 0, untouched.output
    assert "Pruned telemetry" not in untouched.output
    assert db.load_checkpoints("expired")

    result = runner.invoke(app, ["backup", "--prune", "--keep", "1"])
    assert result.exit_code == 0, result.output
    assert "Pruned telemetry: 1 checkpoints, 1 traces" in result.output
    [archive] = (db.db_path.parent / "backups").glob("*.tar.gz")
    restored = tmp_path / "snapshot.db"
    with tarfile.open(archive) as snapshot:
        restored.write_bytes(snapshot.extractfile("data/xclaw.db").read())
    with Database(restored, read_only=True).connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM traces").fetchone()[0] == 0


def test_cli_sync_and_decrypt_backups(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from xclaw.storage.db import Database

    data_dir = tmp_path / "data"
    backup_dir = data_dir / "backups"
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XCLAW_DATA_DIR", str(data_dir))
    monkeypatch.setenv("XCLAW_VAULT_DIR", str(tmp_path / "vault"))
    monkeypatch.setenv("XCLAW_BACKUP_GIT_REMOTE", str(remote))
    monkeypatch.setenv("XCLAW_BACKUP_GIT_BRANCH", "snapshots")
    monkeypatch.setenv("XCLAW_BACKUP_PASSPHRASE", uuid4().hex)
    Database(data_dir / "xclaw.db").init_schema()

    backed_up = runner.invoke(app, ["backup", "--sync-offsite"])
    assert backed_up.exit_code == 0, backed_up.output
    assert "Synced branch: snapshots" in backed_up.output
    [archive] = backup_dir.glob("*.tar.gz")

    synced = runner.invoke(app, [
        "sync-backup", "--backup-dir", str(backup_dir), "--archive", str(archive),
        "--remote", str(remote), "--branch", "backup",
    ])
    assert synced.exit_code == 0, synced.output
    assert "Synced branch: backup" in synced.output
    assert "Payload: xclaw-backup.tar.gz.enc" in synced.output
    dry_run = runner.invoke(app, ["sync-backup", "--dry-run"])
    assert dry_run.exit_code == 0, dry_run.output
    assert "Dry run for branch: snapshots" in dry_run.output

    payload = tmp_path / "download.enc"
    payload.write_bytes(subprocess.check_output([
        "git", "-C", str(remote), "show", "refs/heads/backup:xclaw-backup.tar.gz.enc",
    ]))
    restored = tmp_path / "restored.tar.gz"
    decrypted = runner.invoke(app, ["decrypt-backup", str(payload), "-o", str(restored)])
    assert decrypted.exit_code == 0, decrypted.output
    assert "SHA-256:" in decrypted.output
    assert restored.read_bytes() == archive.read_bytes()
    manifest = tmp_path / "manifest.json"
    manifest.write_bytes(subprocess.check_output([
        "git", "-C", str(remote), "show", "refs/heads/backup:manifest.json",
    ]))
    restored.unlink()
    for args in ([], ["--iterations", "200000"]):
        decrypted = runner.invoke(app, [
            "decrypt-backup", str(payload), "-o", str(restored), "--manifest", str(manifest), *args,
        ])
        assert decrypted.exit_code == 0, decrypted.output
        assert restored.read_bytes() == archive.read_bytes()


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--tier", "missing"], "Choose fast or strong"),
        (["--ask", "  "], "Enter a question."),
    ],
)
def test_chat_rejects_invalid_arguments(args: list[str], message: str) -> None:
    result = runner.invoke(app, ["chat", *args])
    assert result.exit_code == 2
    assert message in result.output


def test_chat_reports_missing_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("openai")
    pytest.importorskip("mcp")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XCLAW_L1_API_KEY", "")
    monkeypatch.setenv("XCLAW_L2_API_KEY", "")

    result = runner.invoke(app, ["chat", "--ask", "Example"])
    assert result.exit_code == 1
    assert "Configure XCLAW_L1_API_KEY" in result.output


@pytest.mark.parametrize("fail", [False, True])
def test_chat_cleans_outputs_on_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail: bool
) -> None:
    pytest.importorskip("openai")
    pytest.importorskip("mcp")
    from xclaw.agent.loop import AgentLoop, AgentStop

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XCLAW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XCLAW_VAULT_DIR", str(tmp_path / "vault"))
    monkeypatch.setenv("XCLAW_L2_API_KEY", "test")
    outputs = tmp_path / "data" / "tool_outputs"

    async def run(agent, *args, **kwargs):
        agent._context.fold({"ok": True, "result": "sample" * 500})
        assert len(list(outputs.rglob("*.json"))) == 1
        if fail:
            raise AgentStop("Test stop")

    monkeypatch.setattr(AgentLoop, "run", run)
    result = runner.invoke(app, ["chat", "--ask", "Example"])
    assert result.exit_code == int(fail)
    assert outputs.is_dir() and not list(outputs.iterdir())


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["run-heartbeat", "--loop", "--interval", "0"], "Invalid value for '--interval'"),
        (["run-heartbeat", "--limit", "0"], "Invalid value for '--limit'"),
        (["resume", "example", "--latest"], "Choose a run ID or --latest."),
    ],
)
def test_pipeline_cli_rejects_invalid_arguments(args: list[str], message: str) -> None:
    result = runner.invoke(app, args)
    assert result.exit_code == 2, result.output
    assert message in result.output


def test_heartbeat_cli_resumes_failed_collection(tmp_path: Path, monkeypatch) -> None:
    from xclaw.storage.db import Database

    pytest.importorskip("openai")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XCLAW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XCLAW_VAULT_DIR", str(tmp_path / "vault"))
    sources = tmp_path / "sources.yaml"
    monkeypatch.setenv("XCLAW_SOURCES_CONFIG", str(sources))

    result = runner.invoke(app, ["run-heartbeat", "--limit", "7"])
    assert result.exit_code == 1, result.output
    assert "Sources config not found" in result.output
    db = Database(tmp_path / "data" / "xclaw.db")
    run_id = db.get_latest_resumable_run()["run_id"]
    assert f"xclaw resume {run_id}" in result.output
    assert db.load_checkpoints(run_id) == {"collect": {"limit": 7}}

    sources.write_text("sources: []\n", encoding="utf-8")
    result = runner.invoke(app, ["resume", "--latest"])
    assert result.exit_code == 0, result.output
    assert run_id in result.output
    assert "No new notes to publish." in result.output
    assert db.load_checkpoints(run_id)["collect"]["limit"] == 7
    assert db.get_pipeline_run(run_id)["status"] == "completed"

    result = runner.invoke(app, ["resume", run_id])
    assert result.exit_code == 1
    assert "not resumable (completed)" in result.output

    result = runner.invoke(app, ["resume", "missing-run"])
    assert result.exit_code == 1
    assert "missing-run was not found" in result.output

    result = runner.invoke(app, ["resume"])
    assert result.exit_code == 1
    assert "No resumable pipeline run found." in result.output

    result = runner.invoke(app, ["run-heartbeat"])
    assert result.exit_code == 0, result.output
    assert "No new notes to publish." in result.output


def test_heartbeat_cli_forwards_loop_options(tmp_path: Path, monkeypatch) -> None:
    pytest.importorskip("openai")
    from xclaw.pipeline.heartbeat import Heartbeat

    monkeypatch.chdir(tmp_path)
    seen = []

    async def run(self, *, interval_minutes, limit, on_result):
        seen.append((interval_minutes, limit, callable(on_result)))

    monkeypatch.setattr(Heartbeat, "run_forever", run)
    result = runner.invoke(app, ["run-heartbeat", "--loop", "--interval", "5", "--limit", "2"])
    assert result.exit_code == 0, result.output
    assert seen == [(5, 2, True)]


@pytest.fixture
def stage4_cli(tmp_path, monkeypatch):
    from xclaw.config import Settings
    from xclaw.models import DocumentRecord, DocumentTier
    from xclaw.storage.db import Database

    monkeypatch.chdir(tmp_path)
    for key in (
        "EMBED_API_KEY", "L1_API_KEY", "L2_API_KEY", "FEISHU_APP_ID", "FEISHU_APP_SECRET",
        "QQ_APP_ID", "QQ_APP_SECRET",
    ):
        monkeypatch.setenv(f"XCLAW_{key}", "")
    monkeypatch.setenv("XCLAW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XCLAW_VAULT_DIR", str(tmp_path / "vault"))
    settings = Settings()
    db = Database(settings.db_path)
    db.init_schema()
    for label, tier in (("lexical", DocumentTier.NOTE), ("inbox", DocumentTier.INBOX)):
        doc = DocumentRecord(
            doc_id=f"doc-{label}",
            doc_tier=tier,
            title=f"Cursor {label}",
            source_type="rss",
            source_url=f"https://example.com/{label}",
            summary="",
            body_markdown="cursor offsets",
            vault_path=f"{tier.value}/{label}.md",
        )
        db.upsert_document_with_chunks(doc, ["cursor offsets"])
    return db, settings


@pytest.mark.parametrize(
    ("args", "exit_code", "expected"),
    [
        (["search", "cursor"], 0, "(doc-lexical)"),
        (["search", "cursor", "--mode", "hybrid"], 0, "(doc-lexical)"),
        (["search", "cursor", "--mode", "bm25", "--include-inbox"], 0, "(doc-inbox)"),
        (["search", "cursor", "--mode", "vector"], 1, "XCLAW_EMBED_API_KEY"),
        (["search", "cursor", "--mode", "invalid"], 2, "Invalid value for '--mode'"),
        (["index-vectors"], 1, "XCLAW_EMBED_API_KEY"),
        (["ask", "  "], 2, "Enter a question."),
        (["ask", "cursor", "--max-hops", "0"], 2, "Invalid value for '--max-hops'"),
        (["ask", "cursor", "--mode", "invalid"], 2, "Invalid value for '--mode'"),
        (["ask", "cursor", "--mode", "vector"], 1, "XCLAW_EMBED_API_KEY"),
        (["ask", "cursor", "--mode", "bm25"], 1, "XCLAW_L1_API_KEY or XCLAW_L2_API_KEY"),
        (["serve"], 1, "XCLAW_FEISHU_APP_ID and XCLAW_FEISHU_APP_SECRET"),
        (["serve", "--interval", "5"], 2, "--interval requires --with-heartbeat"),
        (["serve", "--with-heartbeat", "--interval", "0"], 2, "Invalid value for '--interval'"),
        (["serve-qq"], 1, "XCLAW_QQ_APP_ID and XCLAW_QQ_APP_SECRET"),
        (["serve-qq", "--interval", "5"], 2, "--interval requires --with-heartbeat"),
        (["serve-qq", "--with-heartbeat", "--interval", "0"], 2, "Invalid value for '--interval'"),
        (["serve-all", "--interval", "5"], 2, "--interval requires --with-heartbeat"),
    ],
)
def test_stage4_cli_modes_validation_and_missing_credentials(stage4_cli, args, exit_code, expected):
    result = runner.invoke(app, args)
    assert result.exit_code == exit_code, result.output
    assert expected in result.output


def test_cli_indexes_and_searches_configured_vectors_offline(stage4_cli, monkeypatch):
    from contextlib import asynccontextmanager

    from xclaw import cli

    db, settings = stage4_cli
    operations = []

    class Provider:
        async def embed(self, texts, *, run_id):
            operations.append((texts, run_id))
            return [[1.0, 0.0] for _ in texts]

    @asynccontextmanager
    async def configured_embeddings(*args):
        yield Provider()
        operations.append("closed")

    monkeypatch.setattr(cli, "configured_embeddings", configured_embeddings)
    indexed = runner.invoke(app, ["index-vectors", "--include-inbox"])
    assert indexed.exit_code == 0, indexed.output
    assert "Indexed 2 chunk vectors" in indexed.output
    assert db.list_unembedded_chunks(settings.embed_model, include_inbox=True) == []
    result = runner.invoke(app, ["search", "semantic", "--mode", "vector"])
    assert result.exit_code == 0, result.output
    assert "(doc-lexical)" in result.output and "(doc-inbox)" not in result.output
    assert operations[0][1].startswith("index-")
    assert operations[2][0] == ["semantic"] and operations[2][1].startswith("search-")
    assert operations[1] == operations[3] == "closed"


def test_ask_prints_grounded_answer_sources_and_warning(stage4_cli, monkeypatch):
    from types import SimpleNamespace

    from xclaw.llm.router import ModelRouter

    monkeypatch.setenv("XCLAW_L2_API_KEY", "offline")
    payloads = []

    async def plan(self, messages, schema, **kwargs):
        assert kwargs["tier"] == "strong"
        return schema(sub_queries=["cursor"])

    async def complete(self, messages, **kwargs):
        payloads.append(messages)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(content="Offsets [doc-inbox] [doc-fake]."))
            ]
        )

    monkeypatch.setattr(ModelRouter, "complete_structured", plan)
    monkeypatch.setattr(ModelRouter, "complete", complete)
    result = runner.invoke(
        app, ["ask", "cursor?", "--mode", "bm25", "--max-hops", "1", "--include-inbox"]
    )
    assert result.exit_code == 0, result.output
    assert "Offsets [doc-inbox] [doc-fake]." in result.output
    assert "Verified citations: doc-inbox (precision 50%)" in result.output
    assert "Unverified citations: doc-fake" in result.output
    assert "Sources" in result.output and "https://example.com/inbox" in result.output
    assert len(payloads) == 2


def test_serve_reports_missing_sdk_and_forwards_heartbeat_options(stage4_cli, monkeypatch):
    import sys

    from xclaw.channels import feishu

    monkeypatch.setenv("XCLAW_FEISHU_APP_ID", "cli_offline")
    monkeypatch.setenv("XCLAW_FEISHU_APP_SECRET", "offline")
    with monkeypatch.context() as missing:
        missing.setenv("XCLAW_FEISHU_TRANSPORT", "sdk")
        missing.setitem(sys.modules, "lark_oapi", None)
        result = runner.invoke(app, ["serve"])
        assert result.exit_code == 1, result.output
        assert "uv sync --extra feishu" in result.output

    calls = []

    def run(settings, db, vault, **kwargs):
        calls.append((settings.feishu_app_id, db.db_path, vault.vault_dir, kwargs))

    monkeypatch.setattr(feishu, "run_feishu_server", run)
    result = runner.invoke(app, ["serve", "--with-heartbeat", "--interval", "5"])
    assert result.exit_code == 0, result.output
    _, settings = stage4_cli
    assert calls == [
        (
            "cli_offline",
            settings.db_path,
            settings.vault_dir,
            {"with_heartbeat": True, "interval_minutes": 5},
        )
    ]


def test_serve_all_forwards_selected_channels_and_heartbeat(stage4_cli, monkeypatch):
    from xclaw.channels import runner as channel_runner

    monkeypatch.setenv("XCLAW_QQ_APP_ID", "qq-offline")
    monkeypatch.setenv("XCLAW_QQ_APP_SECRET", "offline")
    monkeypatch.setenv("XCLAW_ONEBOT_WS_URL", "ws://example.test:3001")
    calls = []

    def run(settings, db, vault, **kwargs):
        calls.append((db.db_path, vault.vault_dir, kwargs))

    monkeypatch.setattr(channel_runner, "run_all_bots", run)
    result = runner.invoke(
        app, ["serve-all", "--channels", "qq,onebot", "--with-heartbeat", "--interval", "5"],
    )
    assert result.exit_code == 0, result.output
    _, settings = stage4_cli
    assert calls == [
        (
            settings.db_path, settings.vault_dir,
            {"channels": ["qq", "onebot"], "with_heartbeat": True, "interval_minutes": 5},
        )
    ]


def test_collect_indexes_inbox_only_when_requested(tmp_path, monkeypatch):
    from xclaw.collectors.rss import RSSCollector
    from xclaw.models import RawItem

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XCLAW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XCLAW_VAULT_DIR", str(tmp_path / "vault"))
    sources = tmp_path / "sources.yaml"
    sources.write_text(
        "sources:\n  - {id: feed, name: Demo, type: rss}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("XCLAW_SOURCES_CONFIG", str(sources))

    async def fetch(self, source, client):
        return [
            RawItem(
                source_id=source.id, source_type="rss", external_id="demo",
                url="https://example.test/article", title="Durable cursor",
            )
        ]

    monkeypatch.setattr(RSSCollector, "fetch", fetch)
    assert "No items collected" in runner.invoke(app, ["recent"]).output
    assert runner.invoke(app, ["collect", "--source", "missing"]).exit_code == 1
    assert runner.invoke(app, ["collect", "--no-vault", "--index-inbox"]).exit_code == 2

    result = runner.invoke(app, ["collect", "--source", "feed"])
    assert result.exit_code == 0 and "Collection Summary" in result.output
    assert "Durable cursor" in runner.invoke(app, ["recent"]).output
    query = ["search", "cursor", "--mode", "bm25"]
    assert "No matches" in runner.invoke(app, [*query, "--include-inbox"]).output

    result = runner.invoke(app, ["collect", "--index-inbox"])
    assert result.exit_code == 0, result.output
    assert "No matches" in runner.invoke(app, query).output
    assert "Durable cursor" in runner.invoke(app, [*query, "--include-inbox"]).output
    assert len(list((tmp_path / "vault" / "inbox").rglob("*.md"))) == 1


@pytest.mark.parametrize(
    ("args", "expected_code", "skipped"),
    [
        ([], 0, True),
        (["--max-age-days", "25"], 0, False),
        (["--max-age-days", "0"], 0, False),
        (["--max-age-days", "-1"], 2, False),
    ],
)
def test_collect_max_age_days_option(tmp_path, monkeypatch, args, expected_code, skipped):
    from xclaw.collectors.rss import RSSCollector
    from xclaw.models import RawItem

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XCLAW_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("XCLAW_VAULT_DIR", str(tmp_path / "vault"))
    monkeypatch.setenv("XCLAW_COLLECT_MAX_AGE_DAYS", "10")
    sources = tmp_path / "sources.yaml"
    sources.write_text("sources:\n  - {id: feed, name: Demo, type: rss}\n", encoding="utf-8")
    monkeypatch.setenv("XCLAW_SOURCES_CONFIG", str(sources))
    published = datetime.now(UTC) - timedelta(days=20)
    item = RawItem(
        source_id="feed", source_type="rss", external_id="demo",
        url="https://example.test/article", title="Older article", published_at=published,
    )
    fetch = AsyncMock(return_value=[item])
    monkeypatch.setattr(RSSCollector, "fetch", fetch)

    result = runner.invoke(app, ["collect", *args])
    assert result.exit_code == expected_code, result.output
    assert ("Stale" in result.output) == skipped
    if expected_code == 0:
        fetch.assert_awaited_once()
        recent = runner.invoke(app, ["recent"])
        assert ("Older article" in recent.output) == (not skipped)
    else:
        fetch.assert_not_awaited()


def test_interactive_chat_continues_after_turn_failure(tmp_path, monkeypatch):
    pytest.importorskip("openai")
    pytest.importorskip("mcp")
    from xclaw.agent.loop import AgentLoop, AgentStop

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XCLAW_L2_API_KEY", "test")
    questions = []

    async def run(self, question, registry, *, on_text, on_tool):
        questions.append(question)
        if question == "first":
            on_text("Partial answer")
            raise AgentStop("Turn stopped")
        on_tool("search_knowledge", "done")
        on_text("Continued")

    monkeypatch.setattr(AgentLoop, "run", run)
    result = runner.invoke(app, ["chat"], input="\n first \nsecond\n/exit\n")
    assert result.exit_code == 0, result.output
    assert questions == ["first", "second"]
    assert "Partial answer\nTurn stopped" in result.output
    assert "Tool search_knowledge · done" in result.output
    assert "Continued" in result.output

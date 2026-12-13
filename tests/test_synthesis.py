"""Stage 3.3 acceptance and retry coverage for L2 synthesis and Digest."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from xclaw.cli import app
from xclaw.models import (
    DocumentRecord,
    DocumentTier,
    RawItem,
    RawItemStatus,
    SourceConfig,
    SourceType,
)
from xclaw.storage.db import Database, raw_item_from_row
from xclaw.storage.vault import MarkdownVault


def _insert_item(
    db: Database, title: str, url: str, source_type: SourceType
) -> tuple[int, RawItem]:
    db.upsert_source(SourceConfig(id=source_type.value, name=source_type.value, type=source_type))
    item = RawItem(
        source_id=source_type.value,
        source_type=source_type,
        external_id=url.rsplit("/", 1)[-1],
        url=url,
        title=title,
        summary="The release improves durable agent execution with cursor checkpoints.",
        content="A transactional cursor resumes execution without repeating finished work.",
        authors=["Béa Liang"],
        tags=["智能体"],
        extra={"pdf_url": f"{url}.pdf"} if source_type == SourceType.ARXIV else {},
    )
    item_id, inserted = db.insert_raw_item(item)
    assert inserted and item_id is not None
    return item_id, item


def _index_history(db: Database, vault: Path) -> None:
    history = DocumentRecord(
        doc_id="doc-A",
        title="Durable agent execution checkpoints",
        source_type=SourceType.RSS,
        source_url="https://example.test/history",
        summary="The older design persisted only the completed step number.",
        body_markdown="# Durable agent execution checkpoints\n",
        tags=["cursor", "checkpoints"],
        vault_path="notes/2026-11-10/doc-A.md",
    )
    path = vault / history.vault_path
    path.parent.mkdir(parents=True)
    path.write_text(history.body_markdown, encoding="utf-8")
    db.upsert_document_with_chunks(history, [history.title + "\n" + history.summary])
    inbox = history.model_copy(
        update={
            "doc_id": "inbox-decoy",
            "doc_tier": DocumentTier.INBOX,
            "summary": "An indexed inbox item that must stay outside the L2 history.",
            "vault_path": "inbox/decoy.md",
        }
    )
    db.upsert_document_with_chunks(inbox, [inbox.title + "\n" + inbox.summary])


def _note_payload(related_doc_ids: list[str] | None = None) -> dict:
    return {
        "title": "Beacon replay cursor",
        "summary": "A durable cursor records completed operations.",
        "key_takeaways": ["Persist the cursor before advancing to the next operation."],
        "technical_analysis": "A transactional write keeps the cursor consistent.",
        "comparison_with_existing": (
            "The new cursor adds per-operation checkpoints to the older step counter."
            if related_doc_ids
            else ""
        ),
        "related_doc_ids": related_doc_ids or [],
        "tags": ["工作流", "checkpoints"],
    }


def _frontmatter(path: Path) -> dict:
    opening, metadata, _ = path.read_text(encoding="utf-8").split("---\n", 2)
    assert opening == ""
    return yaml.safe_load(metadata)


def test_digest_cli_retrieves_history_and_indexes_new_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("openai")
    from xclaw.llm.router import ModelRouter

    data_dir = tmp_path / "data"
    vault = tmp_path / "vault"
    monkeypatch.setenv("XCLAW_DATA_DIR", str(data_dir))
    monkeypatch.setenv("XCLAW_VAULT_DIR", str(vault))
    monkeypatch.setenv("XCLAW_PROFILE_PATH", str(tmp_path / "missing-profile.md"))
    monkeypatch.setenv("XCLAW_L1_API_KEY", "test-l1")
    monkeypatch.setenv("XCLAW_L2_API_KEY", "test-l2")
    monkeypatch.setenv("XCLAW_EMBED_API_KEY", "")
    monkeypatch.setenv("XCLAW_L1_MIN_SCORE", "6.5")
    monkeypatch.setenv("XCLAW_L2_MAX_ITEMS", "1")

    db = Database(data_dir / "xclaw.db")
    db.init_schema()
    main_id, main_item = _insert_item(
        db,
        "Durable agent execution",
        "https://example.test/paper",
        SourceType.ARXIV,
    )
    duplicate_id, duplicate = _insert_item(
        db,
        "Execution cursor release",
        "https://example.test/release",
        SourceType.GITHUB_RELEASES,
    )
    with db.connect() as conn:
        cluster_id = db.assign_raw_cluster(conn, main_id, None, datetime.now(UTC))
        db.assign_raw_cluster(conn, duplicate_id, cluster_id, datetime.now(UTC))
    _index_history(db, vault)

    calls: list[tuple[str, str]] = []

    async def complete(self, messages, schema, *, tier, run_id, response_format):
        assert response_format == {"type": "json_object"}
        calls.append((tier, run_id))
        self._db.record_trace(
            run_id=run_id,
            span_name="llm.complete",
            model="test",
            prompt_tokens=12,
            completion_tokens=3,
            cost_usd=0.001,
            latency_ms=1,
            metadata={"tier": tier, "cost_known": True},
        )
        if tier == "fast":
            return schema(
                relevance=9,
                novelty=8,
                reason="Concrete runtime improvement",
                tags=[
                    "cursor",
                    "checkpoints",
                ],
            )
        prompt = json.dumps(messages, ensure_ascii=False)
        assert "doc-A" in prompt
        assert "The older design persisted only the completed step number." in prompt
        assert "inbox-decoy" not in prompt
        representative = json.loads(messages[-1]["content"])["representative"]
        assert representative["authors"] == main_item.authors
        assert representative["source_tags"] == main_item.tags
        assert representative["source_metadata"] == main_item.extra
        assert "fulltext_source" not in representative
        return schema.model_validate(_note_payload(["doc-A", "unknown-doc"]))

    monkeypatch.setattr(ModelRouter, "complete_structured", complete)
    runner = CliRunner()
    result = runner.invoke(app, ["digest", "--limit", "1"])
    assert result.exit_code == 0, result.output
    assert [tier for tier, _ in calls] == ["fast", "strong"]
    assert calls[0][1] == calls[1][1]

    note_id = f"note-{main_item.url_hash[:12]}"
    note = db.get_document(note_id)
    assert note is not None and note["doc_tier"] == DocumentTier.NOTE
    note_path = vault / note["vault_path"]
    markdown = note_path.read_text(encoding="utf-8")
    assert markdown == note["body_markdown"]
    assert note_path.parent.parent == vault / "notes"
    assert note_path.name.startswith(f"{note_id}-")
    assert _frontmatter(note_path)["doc_id"] == note_id
    assert _frontmatter(note_path)["related_doc_ids"] == ["doc-A"]
    assert "[[doc-A]]" in markdown
    assert main_item.url in markdown
    assert duplicate.url in markdown
    assert "The new cursor adds per-operation checkpoints" in markdown

    with db.connect() as conn:
        row = conn.execute(
            "SELECT raw_item_id, cluster_id FROM documents WHERE doc_id = ?", (note_id,)
        ).fetchone()
        digest = conn.execute(
            "SELECT doc_id, vault_path, body_markdown FROM documents WHERE doc_tier = 'digest'"
        ).fetchone()
    assert tuple(row) == (main_id, cluster_id)
    assert digest is not None
    digest_path = vault / digest["vault_path"]
    assert digest_path.parent == vault / "digests"
    assert digest_path.name.endswith(f"-{calls[0][1]}.md")
    assert digest_path.read_text(encoding="utf-8") == digest["body_markdown"]
    assert note_id in digest["body_markdown"]
    digest_metadata = _frontmatter(digest_path)
    assert digest_metadata["doc_id"] == digest["doc_id"]
    stats = digest_metadata["stats"]
    assert stats["input_items"] == 1
    assert stats["selected"] == stats["synthesized"] == 1
    assert stats["prompt_tokens"] == 24
    assert stats["completion_tokens"] == 6
    assert stats["cost_usd"] == pytest.approx(0.002)
    raw = {item["id"]: item["status"] for item in db.list_raw_items()}
    assert raw[main_id] == RawItemStatus.SYNTHESIZED
    assert raw[duplicate_id] == RawItemStatus.DEDUPED

    search = runner.invoke(app, ["search", "Beacon replay cursor"])
    assert search.exit_code == 0, search.output
    assert "Beacon replay cursor" in search.output
    assert f"({note_id})" in search.output


def test_cluster_representative_round_trips_source_metadata(tmp_path: Path) -> None:
    db = Database(tmp_path / "data" / "xclaw.db")
    db.init_schema()
    item_id, expected = _insert_item(
        db, "Durable agent execution", "https://example.test/paper", SourceType.ARXIV
    )
    with db.connect() as conn:
        cluster_id = db.assign_raw_cluster(conn, item_id, None, datetime.now(UTC))

    row = db.get_cluster_representative(cluster_id)
    assert row is not None
    item = raw_item_from_row(row)
    assert item.authors == ["Béa Liang"]
    assert item.tags == ["智能体"]
    assert item.extra == {"pdf_url": "https://example.test/paper.pdf"}
    assert item == expected


@pytest.mark.parametrize(
    ("related_ids", "comparison"),
    [([], ""), (["doc-A"], ""), (["unknown-doc"], "Ungrounded comparison.")],
)
async def test_synthesis_continues_without_a_grounded_historical_comparison(
    tmp_path: Path, related_ids: list[str], comparison: str
) -> None:
    from xclaw.pipeline.synthesize import run_synthesis

    db = Database(tmp_path / "data" / "xclaw.db")
    db.init_schema()
    vault = MarkdownVault(tmp_path / "vault")
    _index_history(db, vault.vault_dir)
    weak_id, weak_item = _insert_item(
        db, "Python packaging wheel ABI", "https://example.test/weak", SourceType.RSS
    )
    related_id, related_item = _insert_item(
        db, "Durable agent execution", "https://example.test/related", SourceType.ARXIV
    )
    with db.connect() as conn:
        weak_cluster = db.assign_raw_cluster(conn, weak_id, None, datetime.now(UTC))
        related_cluster = db.assign_raw_cluster(conn, related_id, None, datetime.now(UTC))
    for item_id in (weak_id, related_id):
        db.save_triage_result(
            item_id, status=RawItemStatus.NEW, score=9, reason="Relevant", tags=["cursor"]
        )

    class Router:
        async def complete_structured(self, messages, schema, **options):
            payload = json.loads(messages[-1]["content"])
            assert "doc-A" in [doc["doc_id"] for doc in payload["historical_notes"]]
            if payload["representative"]["url"] == weak_item.url:
                return schema.model_validate(
                    {
                        **_note_payload(related_ids),
                        "comparison_with_existing": comparison,
                    }
                )
            return schema.model_validate(_note_payload(["doc-A"]))

    weak_note, related_note = await run_synthesis(
        db, vault, Router(), cluster_ids=[weak_cluster, related_cluster], run_id="digest-weak"
    )
    assert weak_note.doc_id == vault.note_doc_id(weak_item)
    assert related_note.doc_id == vault.note_doc_id(related_item)
    assert _frontmatter(vault.vault_dir / weak_note.vault_path)["related_doc_ids"] == []
    assert "## Comparison with existing notes" not in weak_note.body_markdown
    assert "[[doc-A]]" in related_note.body_markdown
    assert "## Comparison with existing notes" in related_note.body_markdown
    assert {row["status"] for row in db.list_raw_items()} == {RawItemStatus.SYNTHESIZED}


async def test_synthesis_repairs_vault_failure_without_another_model_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("openai")
    from xclaw.pipeline.synthesize import run_synthesis

    db = Database(tmp_path / "data" / "xclaw.db")
    db.init_schema()
    vault = MarkdownVault(tmp_path / "vault")
    raw_id, raw_item = _insert_item(
        db, "Durable agent execution", "https://example.test/paper", SourceType.ARXIV
    )
    with db.connect() as conn:
        cluster_id = db.assign_raw_cluster(conn, raw_id, None, datetime.now(UTC))
    db.save_triage_result(raw_id, status=RawItemStatus.NEW, score=9, reason="Relevant")

    class Router:
        calls = 0

        async def complete_structured(self, messages, schema, **options):
            self.calls += 1
            return schema.model_validate(_note_payload())

    router = Router()
    write = vault.write_document

    def fail(doc):
        raise OSError("temporary vault failure")

    monkeypatch.setattr(vault, "write_document", fail)
    options = {"cluster_ids": [cluster_id], "run_id": "digest-retry"}
    with pytest.raises(OSError, match="temporary vault failure"):
        await run_synthesis(db, vault, router, **options)

    note_id = f"note-{raw_item.url_hash[:12]}"
    saved = db.get_document(note_id)
    assert saved is not None
    assert db.list_raw_items(item_ids=[raw_id])[0]["status"] == RawItemStatus.NEW
    assert not (vault.vault_dir / saved["vault_path"]).exists()
    with db.connect() as conn:
        chunk_count = conn.execute(
            "SELECT count(*) FROM chunks WHERE doc_id = ?", (note_id,)
        ).fetchone()[0]

    monkeypatch.setattr(vault, "write_document", write)
    notes = await run_synthesis(db, vault, router, **options)
    assert [note.doc_id for note in notes] == [note_id]
    assert router.calls == 1
    assert (vault.vault_dir / saved["vault_path"]).read_text(encoding="utf-8") == saved[
        "body_markdown"
    ]
    assert db.list_raw_items(item_ids=[raw_id])[0]["status"] == RawItemStatus.SYNTHESIZED
    with db.connect() as conn:
        assert (
            conn.execute("SELECT count(*) FROM chunks WHERE doc_id = ?", (note_id,)).fetchone()[0]
            == chunk_count
        )


@pytest.mark.parametrize(("configured", "override"), [(2, None), (1, 2)])
async def test_synthesis_bounds_concurrent_clusters_and_returns_input_order(
    tmp_path, monkeypatch, configured, override,
):
    from xclaw.pipeline.synthesize import run_synthesis

    monkeypatch.setenv("XCLAW_L2_CONCURRENCY", str(configured))
    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    vault = MarkdownVault(tmp_path / "vault")
    now = datetime.now(UTC)
    items = [
        _insert_item(db, f"Paper {number}", f"https://example.test/paper-{number}", SourceType.RSS)
        for number in range(3)
    ]
    with db.connect() as conn:
        clusters = [db.assign_raw_cluster(conn, raw_id, None, now) for raw_id, _ in items]
    for raw_id, _ in items:
        db.save_triage_result(raw_id, status=RawItemStatus.NEW, score=9, reason="Relevant")

    started = {item.title: asyncio.Event() for _, item in items}
    release = {item.title: asyncio.Event() for _, item in items}
    calls = []

    class Router:
        async def complete_structured(self, messages, schema, *, tier, run_id, response_format):
            title = json.loads(messages[-1]["content"])["representative"]["title"]
            calls.append(title)
            started[title].set()
            await release[title].wait()
            return schema.model_validate(_note_payload())

    first, second, third = [item for _, item in items]
    task = asyncio.create_task(run_synthesis(
        db, vault, Router(), cluster_ids=[*clusters, clusters[0]], run_id="overlap", now=now,
        concurrency=override,
    ))
    try:
        async with asyncio.timeout(5):
            await started[first.title].wait()
            await started[second.title].wait()
            assert not started[third.title].is_set()
            release[second.title].set()
            await started[third.title].wait()
            assert db.has_document(vault.note_doc_id(second))
            assert not db.has_document(vault.note_doc_id(first))
            release[first.title].set()
            release[third.title].set()
            notes = await task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert sorted(calls) == sorted(started)
    assert [note.doc_id for note in notes] == [vault.note_doc_id(item) for _, item in items]
    assert {row["status"] for row in db.list_raw_items()} == {RawItemStatus.SYNTHESIZED}
    assert all((vault.vault_dir / note.vault_path).is_file() for note in notes)


async def test_synthesis_includes_arxiv_sections_and_reuses_indexed_note(tmp_path, monkeypatch):
    from xclaw.config import Settings
    from xclaw.pipeline import ingest
    from xclaw.pipeline.synthesize import run_synthesis

    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    vault = MarkdownVault(tmp_path / "vault")
    now = datetime.now(UTC)
    raw_id, item = _insert_item(db, "Cursor evaluation", "https://arxiv.org/abs/2612.00001v2",
                                SourceType.ARXIV)
    with db.connect() as conn:
        cluster_id = db.assign_raw_cluster(conn, raw_id, None, now)
    db.save_triage_result(raw_id, status=RawItemStatus.NEW, score=9, reason="Relevant")
    settings = Settings(
        _env_file=None, arxiv_fulltext_enabled=True, arxiv_fulltext_max_chars=14_000
    )
    downloads = []
    payloads = []

    async def download(url, *, timeout_seconds, max_bytes):
        downloads.append(url)
        text = "We measured replay over 400 trials. " * 500
        return f"<article><h2>Experiments</h2><p>{text}</p></article>".encode()

    monkeypatch.setattr(ingest, "fetch_public_https_bytes", download)

    class Router:
        async def complete_structured(self, messages, schema, *, tier, run_id, response_format):
            assert tier == "strong"
            assert "methodology, experimental results, and limitations" in messages[0]["content"]
            payloads.append(json.loads(messages[-1]["content"]))
            return schema.model_validate(_note_payload())

    options = {"cluster_ids": [cluster_id], "run_id": "fulltext", "settings": settings}
    [note] = await run_synthesis(db, vault, Router(), **options)
    assert note.doc_id == vault.note_doc_id(item)
    assert await run_synthesis(db, vault, Router(), **options) == [note]
    assert downloads == ["https://arxiv.org/html/2612.00001v2"]
    [payload] = payloads
    representative = payload["representative"]
    assert representative["summary"] == item.summary
    assert representative["fulltext_source"] == "arxiv_html"
    assert representative["content"].startswith("## Experiments\n\nWe measured replay")
    assert 12_000 < len(representative["content"]) <= settings.arxiv_fulltext_max_chars
    assert db.list_raw_items(item_ids=[raw_id])[0]["content"] == item.content


@pytest.mark.parametrize("with_filtered_item", [False, True])
def test_digest_cli_skips_publish_without_new_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_filtered_item: bool
) -> None:
    pytest.importorskip("openai")
    from xclaw.llm.router import ModelRouter

    data_dir = tmp_path / "data"
    vault = tmp_path / "vault"
    monkeypatch.setenv("XCLAW_DATA_DIR", str(data_dir))
    monkeypatch.setenv("XCLAW_VAULT_DIR", str(vault))
    monkeypatch.setenv("XCLAW_PROFILE_PATH", str(tmp_path / "missing-profile.md"))
    monkeypatch.setenv("XCLAW_L1_API_KEY", "test-l1" if with_filtered_item else "")
    monkeypatch.setenv("XCLAW_L2_API_KEY", "test-l2" if with_filtered_item else "")
    monkeypatch.setenv("XCLAW_EMBED_API_KEY", "")
    monkeypatch.setenv("XCLAW_L1_MIN_SCORE", "6.5")

    db = Database(data_dir / "xclaw.db")
    db.init_schema()
    if with_filtered_item:
        _insert_item(db, "Weather", "https://example.test/weather", SourceType.RSS)

    calls = []

    async def complete(self, messages, schema, *, tier, run_id, response_format):
        calls.append(tier)
        assert tier == "fast"
        return schema(relevance=1, novelty=1, reason="Not relevant", tags=[])

    monkeypatch.setattr(ModelRouter, "complete_structured", complete)
    result = CliRunner().invoke(app, ["digest"])
    assert result.exit_code == 0, result.output
    assert "No new notes to publish." in result.output
    assert calls == (["fast"] if with_filtered_item else [])
    assert not list((vault / "digests").glob("*.md"))
    assert db.get_stats()["documents_count"] == db.get_stats()["chunks_count"] == 0

    with db.connect() as conn:
        row = conn.execute("SELECT status, stats_json FROM pipeline_runs").fetchone()
    assert row["status"] == "completed"
    stats = json.loads(row["stats_json"])
    assert stats["input_items"] == stats["filtered"] == int(with_filtered_item)
    assert stats["synthesized"] == 0
    assert stats["digest_doc_id"] is None


def test_digest_cli_publishes_scored_backlog_and_skips_idle_repeat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("openai")
    from xclaw.llm.router import ModelRouter

    data_dir = tmp_path / "data"
    vault = tmp_path / "vault"
    monkeypatch.setenv("XCLAW_DATA_DIR", str(data_dir))
    monkeypatch.setenv("XCLAW_VAULT_DIR", str(vault))
    monkeypatch.setenv("XCLAW_L1_API_KEY", "")
    monkeypatch.setenv("XCLAW_L2_API_KEY", "test-l2")
    monkeypatch.setenv("XCLAW_EMBED_API_KEY", "")
    monkeypatch.setenv("XCLAW_L1_MIN_SCORE", "6.5")
    monkeypatch.setenv("XCLAW_L2_CANDIDATE_WINDOW_DAYS", "30")

    db = Database(data_dir / "xclaw.db")
    db.init_schema()
    raw_id, _ = _insert_item(
        db, "Durable execution", "https://example.test/backlog", SourceType.ARXIV
    )
    with db.connect() as conn:
        db.assign_raw_cluster(conn, raw_id, None, datetime.now(UTC))
    db.save_triage_result(raw_id, status=RawItemStatus.NEW, score=9, reason="Previously scored")

    calls = []

    async def complete(self, messages, schema, *, tier, run_id, response_format):
        calls.append(tier)
        assert tier == "strong"
        return schema.model_validate(_note_payload())

    monkeypatch.setattr(ModelRouter, "complete_structured", complete)
    runner = CliRunner()
    result = runner.invoke(app, ["digest"])
    assert result.exit_code == 0, result.output
    assert "Digest:" in result.output
    files = list((vault / "digests").glob("*.md"))
    assert len(files) == 1
    assert db.get_stats()["documents_count"] == 2

    repeated = runner.invoke(app, ["digest"])
    assert repeated.exit_code == 0, repeated.output
    assert "No new notes to publish." in repeated.output
    assert calls == ["strong"]
    assert list((vault / "digests").glob("*.md")) == files
    assert db.get_stats()["documents_count"] == 2

    with db.connect() as conn:
        rows = conn.execute(
            "SELECT status, stats_json FROM pipeline_runs ORDER BY rowid"
        ).fetchall()
    assert [row["status"] for row in rows] == ["completed", "completed"]
    stats = [json.loads(row["stats_json"]) for row in rows]
    assert stats[0]["input_items"] == 0 and stats[0]["synthesized"] == 1
    assert stats[0]["digest_doc_id"] is not None
    assert stats[1]["digest_doc_id"] is None

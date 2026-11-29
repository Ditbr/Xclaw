"""Tests for URL normalization, SQLite storage, idempotency, FTS5 search, and Markdown Vault."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from xclaw.models import RawItem, SourceConfig, SourceType, compute_url_hash, normalize_url
from xclaw.storage.db import Database
from xclaw.storage.vault import MarkdownVault, chunk_text


def test_url_normalization_strips_tracking_and_trailing_slash() -> None:
    u1 = "HTTPS://Example.com/posts/agent-memory/?utm_source=twitter&b=2&a=1"
    u2 = "https://example.com/posts/agent-memory?a=1&b=2&utm_medium=feed"
    assert normalize_url(u1) == normalize_url(u2)
    assert compute_url_hash(u1) == compute_url_hash(u2)


def test_database_idempotent_insert_and_fts_search(tmp_path: Path) -> None:
    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    vault = MarkdownVault(tmp_path / "vault")

    src = SourceConfig(id="arxiv-test", name="arXiv Test", type=SourceType.ARXIV)
    db.upsert_source(src)

    abstract = (
        "We introduce a hybrid BM25 and vector retrieval memory system for long-horizon agents."
    )
    item = RawItem(
        source_id="arxiv-test",
        source_type=SourceType.ARXIV,
        external_id="2601.00001v1",
        url="https://arxiv.org/abs/2601.00001v1?utm_source=rss",
        title="Hierarchical Episodic Memory for Autonomous Agents",
        summary=abstract,
        content=abstract,
        authors=["Alice", "Bob"],
        tags=["cs.AI", "memory"],
        published_at=datetime(2026, 11, 28, 12, 0, tzinfo=UTC),
    )

    row_id_1, inserted_1 = db.insert_raw_item(item)
    assert inserted_1 is True
    assert row_id_1 is not None

    # Re-inserting same URL (without tracking params) must deduplicate
    item_dup = item.model_copy(update={"url": "https://arxiv.org/abs/2601.00001v1"})
    row_id_2, inserted_2 = db.insert_raw_item(item_dup)
    assert inserted_2 is False
    assert row_id_2 == row_id_1

    # Write Markdown vault note and index into FTS5
    doc, chunks = vault.write_inbox_note(item, raw_item_id=row_id_1)
    assert (tmp_path / "vault" / doc.vault_path).exists()
    db.upsert_document_with_chunks(doc, chunks)

    hits = db.search_fts("episodic memory")
    assert len(hits) == 1
    assert hits[0]["doc_id"] == doc.doc_id
    assert "Autonomous Agents" in hits[0]["title"]

    stats = db.get_stats()
    assert stats["raw_items_count"] == 1
    assert stats["documents_count"] == 1
    assert stats["chunks_count"] >= 1


def test_chunk_text_splits_long_content_with_overlap() -> None:
    para = "Agentic RAG improves multi-hop reasoning. " * 40
    chunks = chunk_text(para, max_chars=200, overlap=40)
    assert len(chunks) > 3
    assert all(len(c) <= 200 for c in chunks)

"""Tests for URL normalization, SQLite storage, idempotency, FTS5 search, and Markdown Vault."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from xclaw.models import (
    DocumentRecord,
    RawItem,
    SourceConfig,
    SourceType,
    compute_url_hash,
    normalize_url,
)
from xclaw.storage.db import SCHEMA_SQL, Database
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

    assert db.search_fts("episodic memory") == []
    hits = db.search_fts("episodic memory", include_inbox=True)
    assert len(hits) == 1
    assert hits[0]["doc_id"] == doc.doc_id
    assert "Autonomous Agents" in hits[0]["title"]

    stats = db.get_stats()
    assert stats["raw_items_count"] == 1
    assert stats["documents_count"] == 1
    assert stats["chunks_count"] >= 1


@pytest.mark.parametrize(
    ("query", "matches"),
    [
        ("tool-use", True),
        ("C++", True),
        ('"unclosed', True),
        ("OR", True),
        ("tool:use", True),
        ("*tool-use", True),
        ("", False),
        ('"*:-', False),
        ("tool\ue000use", False),
        ("term\ue000value", True),
        ("信息情报", True),
        ("主", True),
        ("主动情报", False),
        ("中文标签", True),
        ("主动式 tool-use", True),
    ],
)
def test_fts_searches_literal_terms_and_contiguous_han(
    tmp_path: Path, query: str, matches: bool
) -> None:
    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    content = '主动式信息情报 for tool-use in C++ OR Rust. "unclosed term\ue000value'
    doc = DocumentRecord(
        doc_id="synthesis",
        title="Collected themes",
        source_type=SourceType.ARXIV,
        source_url="https://example.com",
        summary="",
        body_markdown=content,
        tags=["实验中文标签"],
        vault_path="notes/synthesis.md",
    )
    db.upsert_document_with_chunks(doc, [content])
    hits = db.search_fts(query)
    assert bool(hits) is matches
    if matches:
        assert hits[0]["content"] == content


def test_existing_index_is_rebuilt_and_legacy_inbox_is_hidden(tmp_path: Path) -> None:
    db = Database(tmp_path / "xclaw.db")
    with db.connect() as conn:
        conn.executescript(
            "\n".join(line for line in SCHEMA_SQL.splitlines() if "doc_tier TEXT" not in line)
            + """
            CREATE VIRTUAL TABLE chunks_fts USING fts5(
                content, title, tags, content='chunks', content_rowid='id'
            );
            CREATE TRIGGER chunks_ai AFTER INSERT ON chunks BEGIN
                INSERT INTO chunks_fts(rowid, content, title, tags)
                VALUES (new.id, new.content, new.title, new.tags);
            END;
            INSERT INTO documents (doc_id, title, source_type, source_url, vault_path, created_at)
            VALUES ('old-inbox', 'Raw', 'rss', '', 'inbox/2026/test.md', ''),
                   ('old-note', 'Note', 'rss', '', 'notes/test.md', ''),
                   ('old-digest', 'Digest', 'rss', '', 'digests/test.md', '');
            INSERT INTO chunks (doc_id, chunk_index, content, created_at)
            VALUES ('old-inbox', 0, '主动式信息情报', ''),
                   ('old-note', 0, '主动式信息情报', ''),
                   ('old-digest', 0, '主动式信息情报', '');
            """
        )
    db.init_schema()
    db.init_schema()
    assert {row["doc_id"] for row in db.search_fts("信息情报")} == {"old-note", "old-digest"}
    assert len(db.search_fts("信息情报", include_inbox=True)) == 3

    with db.connect() as conn:
        conn.execute("UPDATE chunks SET content = '替换内容' WHERE doc_id = 'old-note'")
        conn.execute("DELETE FROM documents WHERE doc_id = 'old-inbox'")
    assert [row["doc_id"] for row in db.search_fts("替换")] == ["old-note"]
    remaining = db.search_fts("信息情报", include_inbox=True)
    assert [row["doc_id"] for row in remaining] == ["old-digest"]


def test_chunk_text_splits_long_content_with_overlap() -> None:
    para = "Agentic RAG improves multi-hop reasoning. " * 40
    chunks = chunk_text(para, max_chars=200, overlap=40)
    assert len(chunks) > 3
    assert all(len(c) <= 200 for c in chunks)

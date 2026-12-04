"""Tests for URL normalization, SQLite storage, idempotency, FTS5 search, and Markdown Vault."""

from __future__ import annotations

import sqlite3
import tarfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from sqlite3 import IntegrityError

import pytest

from xclaw.config import load_effective_sources
from xclaw.models import (
    DocumentRecord,
    DocumentTier,
    RawItem,
    SourceConfig,
    SourceType,
    compute_url_hash,
    normalize_url,
)
from xclaw.storage.backup import create_workspace_backup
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


def test_chat_memory_and_app_settings_migrate_idempotently(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    with db.connect() as conn:
        conn.executescript(SCHEMA_SQL)
        conn.execute("DROP TABLE chat_messages")
        conn.execute("DROP TABLE app_settings")
    db.init_schema()

    first = db.append_chat_message("one", "user", "你好")
    second = db.append_chat_message("one", "assistant", "欢迎")
    assert first < second
    db.append_chat_turn("two", "Question", "Answer")
    db.append_chat_turn("one", "Another question", "Another answer")
    with pytest.raises(IntegrityError):
        db.append_chat_message("one", "system", "invalid role")
    db.set_app_setting("profile_override", "Old profile")
    db.set_app_setting("profile_override", "New profile")

    db.init_schema()
    reopened = Database(db.db_path)
    assert reopened.get_app_setting("profile_override") == "New profile"
    assert reopened.delete_app_setting("profile_override") is True
    assert reopened.delete_app_setting("profile_override") is False
    assert reopened.get_app_setting("profile_override") is None
    assert reopened.list_recent_chat_messages("one", limit=3) == [
        {"role": "assistant", "content": "欢迎"},
        {"role": "user", "content": "Another question"},
        {"role": "assistant", "content": "Another answer"},
    ]
    assert reopened.list_recent_chat_messages("one", limit=0) == []
    assert reopened.clear_chat_messages("one") == 4
    assert reopened.clear_chat_messages("one") == 0
    assert len(reopened.list_recent_chat_messages("two")) == 2


def test_latest_digest_uses_creation_time_and_digest_tier(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    db.init_schema()
    assert db.get_latest_digest() is None
    newest = DocumentRecord(
        doc_id="digest-new",
        doc_tier="digest",
        title="Newest",
        source_type="digest",
        source_url="",
        summary="Summary",
        body_markdown="Content",
        tags=["digest"],
        vault_path="digests/new.md",
        created_at=datetime(2026, 12, 2, tzinfo=UTC),
    )
    older = newest.model_copy(
        update={"doc_id": "digest-old", "created_at": datetime(2026, 12, 1, tzinfo=UTC)}
    )
    note = newest.model_copy(
        update={
            "doc_id": "note-new",
            "doc_tier": DocumentTier.NOTE,
            "created_at": datetime(2026, 12, 3, tzinfo=UTC),
        }
    )
    for doc in (newest, older, note):
        db.upsert_document_with_chunks(doc, [])
    assert db.get_latest_digest() == newest


def test_chunk_text_splits_long_content_with_overlap() -> None:
    para = "Agentic RAG improves multi-hop reasoning. " * 40
    chunks = chunk_text(para, max_chars=200, overlap=40)
    assert len(chunks) > 3
    assert all(len(c) <= 200 for c in chunks)


def test_workspace_backup_includes_committed_wal_and_vault(tmp_path: Path) -> None:
    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    vault = tmp_path / "vault"
    (vault / "notes").mkdir(parents=True)
    (vault / "notes" / "example.md").write_text("# Example", encoding="utf-8")
    (vault / ".obsidian").mkdir()
    (vault / ".obsidian" / "config.json").write_text("{}", encoding="utf-8")

    with db.connect() as writer:
        assert writer.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        writer.execute("CREATE TABLE backup_test (value TEXT)")
        writer.execute("INSERT INTO backup_test VALUES ('committed')")
        writer.commit()
        writer.execute("INSERT INTO backup_test VALUES ('uncommitted')")
        assert writer.in_transaction
        assert db.db_path.with_suffix(".db-wal").stat().st_size > 0

        result = create_workspace_backup(db.db_path, vault, tmp_path / "backups")

        assert writer.in_transaction
        writer.rollback()

    assert result.vault_files == 2
    assert result.pruned == []
    assert result.archive_path.stat().st_mode & 0o777 == 0o600
    restored = tmp_path / "restored.db"
    with tarfile.open(result.archive_path) as archive:
        assert "vault" in archive.getnames()
        assert archive.extractfile("vault/notes/example.md").read() == b"# Example"
        assert archive.extractfile("vault/.obsidian/config.json").read() == b"{}"
        restored.write_bytes(archive.extractfile("data/xclaw.db").read())
    assert result.db_size_bytes == restored.stat().st_size > 0
    with closing(sqlite3.connect(restored)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert conn.execute("SELECT value FROM backup_test").fetchall() == [("committed",)]


def test_workspace_backup_rotation_keeps_newest_and_ignores_unrelated_files(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    output = tmp_path / "backups"
    output.mkdir()
    newest_old, oldest = (
        output / f"xclaw-backup-2000010{day}-010000.tar.gz" for day in (2, 1)
    )
    for file in (newest_old, oldest):
        file.touch()
    unrelated = output / "another-backup.tar.gz"
    unrelated.touch()

    result = create_workspace_backup(db.db_path, tmp_path / "absent-vault", output, keep=2)
    assert result.vault_files == 0
    assert result.pruned == [oldest]
    assert set(output.iterdir()) == {result.archive_path, newest_old, unrelated}
    with tarfile.open(result.archive_path) as archive:
        assert archive.getnames() == ["data/xclaw.db"]

    next_result = create_workspace_backup(db.db_path, tmp_path / "absent-vault", output, keep=2)
    assert next_result.archive_path != result.archive_path
    assert next_result.pruned == [newest_old]
    assert set(output.iterdir()) == {result.archive_path, next_result.archive_path, unrelated}


def test_custom_sources_merge_and_delete_preserves_history(tmp_path):
    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    path = tmp_path / "sources.yaml"
    path.write_text("sources:\n  - {id: built-in, name: YAML, type: rss}\n", encoding="utf-8")
    db.upsert_custom_source(SourceConfig(id="built-in", name="Collision", type="rss"))
    source = SourceConfig(
        id="extra", name="Releases", type="github_releases", params={"repos": ["org/project"]},
    )
    db.upsert_custom_source(source)
    renamed = source.model_copy(update={"name": "Updated"})
    db.upsert_custom_source(renamed)
    assert db.list_custom_sources()[1] == renamed
    assert [(row.id, row.name) for row in load_effective_sources(path, db)] == [
        ("built-in", "YAML"), ("extra", "Updated"),
    ]
    raw_id, inserted = db.insert_raw_item(
        RawItem(
            source_id=source.id, source_type=source.type, external_id="v1",
            url="https://github.com/org/project/releases/tag/v1", title="v1",
        )
    )
    assert inserted
    assert db.delete_custom_source(source.id)
    assert not db.delete_custom_source(source.id)
    assert [row.id for row in load_effective_sources(path, db)] == ["built-in"]
    assert db.get_source_enabled_overrides()[source.id] is False
    assert db.list_raw_items()[0]["id"] == raw_id
    db.upsert_custom_source(source)
    assert db.upsert_source(source) is True
    assert db.list_raw_items()[0]["id"] == raw_id


def test_user_memories_crud_isolated_and_persistent(tmp_path):
    path = tmp_path / "xclaw.db"
    db = Database(path)
    db.init_schema()
    first = db.add_user_memory("sender", "  Prefers Python.  ")
    assert first == db.add_user_memory("sender", "Prefers Python.")
    latest = db.add_user_memory("sender", "Works with SQLite.")
    peer = db.add_user_memory("peer", "Prefers Python.")
    assert peer["id"] != first["id"]
    assert set(first) == {"id", "scope_key", "content", "created_at"}
    assert first["content"] == "Prefers Python."
    reopened = Database(path)
    reopened.init_schema()
    assert reopened.list_user_memories("sender") == [latest, first]
    assert reopened.list_user_memories("sender", limit=1) == [latest]
    assert not reopened.delete_user_memory(first["id"], scope_key="peer")
    assert reopened.delete_user_memory(first["id"], scope_key="sender")
    assert not reopened.delete_user_memory(first["id"], scope_key="sender")
    assert reopened.list_user_memories("peer") == [peer]

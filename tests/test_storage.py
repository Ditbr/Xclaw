"""Tests for URL normalization, SQLite storage, idempotency, FTS5 search, and Markdown Vault."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import tarfile
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from sqlite3 import IntegrityError
from unittest.mock import Mock
from uuid import uuid4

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
from xclaw.storage.backup import (
    OFFSITE_STATUS_FILENAME,
    create_workspace_backup,
    decrypt_backup_archive,
    encrypt_backup_archive,
    sync_backup_git,
)
from xclaw.storage.db import SCHEMA_SQL, Database
from xclaw.storage.vault import MarkdownVault, chunk_text


def test_url_normalization_strips_tracking_and_trailing_slash() -> None:
    u1 = "HTTPS://Example.com/posts/agent-memory/?utm_source=twitter&b=2&a=1"
    u2 = "https://example.com/posts/agent-memory?a=1&b=2&utm_medium=feed"
    assert normalize_url(u1) == normalize_url(u2)
    assert compute_url_hash(u1) == compute_url_hash(u2)


def test_telemetry_indexes_and_connection_synchronous(tmp_path: Path) -> None:
    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    with db.connect() as conn:
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1
        indexes = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
    assert {"idx_traces_created_at", "idx_traces_run_id", "idx_checkpoints_created_at"} <= indexes
    with Database(db.db_path, read_only=True).connect() as conn:
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1


def test_summary_history_filters_by_chat_and_time_and_clamps_limit(tmp_path):
    db = Database(tmp_path / "chat.db")
    db.init_schema()
    since = "2026-01-01T06:00:00+00:00"
    with db.connect() as conn:
        conn.executemany(
            "INSERT INTO chat_messages (chat_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            [("room", "user", str(i), since) for i in range(205)] + [
                ("other", "user", "another chat", since),
                ("room", "assistant", "older", "2026-01-01T05:00:00+00:00"),
            ],
        )
    rows = db.list_chat_messages_for_summary("room", limit=500, since_iso=since)
    assert [row["content"] for row in rows] == [str(i) for i in range(5, 205)]
    assert rows[-1] == {"id": 205, "role": "user", "content": "204", "created_at": since}
    assert db.list_chat_messages_for_summary("room", limit=0) == rows[-1:]
    assert db.list_chat_messages_for_summary("room") == rows[-80:]
    assert db.list_chat_messages_for_summary("missing") == []


def test_update_watch_job_storage_limits_mutation_to_given_chat_and_fields(tmp_path):
    db = Database(tmp_path / "jobs.db")
    db.init_schema()
    job = db.create_watch_job(
        chat_id="room", kind="watch", title="Releases", query_or_message="Find updates",
        schedule_kind="daily", schedule_value="09:00", next_run_at="2026-01-01T01:00:00Z",
    )
    assert db.update_watch_job(job["id"], chat_id="other", enabled=False) is None
    assert db.update_watch_job(job["id"], chat_id="other") is None
    assert db.update_watch_job(job["id"] + 1, title="Missing") is None
    assert db.update_watch_job(job["id"], chat_id="room") == job
    updated = db.update_watch_job(job["id"], chat_id="room", title="Bob's releases", enabled=False)
    assert updated == {**job, "title": "Bob's releases", "enabled": 0}
    assert db.get_watch_job(job["id"]) == updated


@pytest.mark.parametrize("missing", [
    ("created_by", "owner_label"), ("created_by",), ("owner_label",),
])
def test_watch_job_ownership_migration_and_updates(tmp_path, missing):
    db = Database(tmp_path / "legacy.db")
    db.init_schema()
    fields = {
        "chat_id": "oc_room",
        "kind": "watch",
        "title": "Topic",
        "query_or_message": "Updates",
        "schedule_kind": "monthly",
        "schedule_value": "LAST 09:00",
        "next_run_at": "2027-01-31T01:00:00+00:00",
    }
    original = db.create_watch_job(**fields, created_by="  ou_creator ", owner_label=" 团队 ")
    assert (original["created_by"], original["owner_label"]) == ("ou_creator", "团队")
    with db.connect() as conn:
        for column in missing:
            conn.execute(f"ALTER TABLE watch_jobs DROP COLUMN {column}")

    db.init_schema()
    db.init_schema()
    assert db.get_watch_job(original["id"]) == {**original, **dict.fromkeys(missing)}
    assert db.update_watch_job_owner(original["id"], "  研究组  ")
    assert db.get_watch_job(original["id"])["owner_label"] == "研究组"
    assert db.update_watch_job_owner(original["id"], "   ")
    assert db.get_watch_job(original["id"])["owner_label"] is None
    assert not db.update_watch_job_owner(original["id"] + 1, None)
    blank = db.create_watch_job(**fields, created_by="  ", owner_label="")
    assert blank["created_by"] is blank["owner_label"] is None


def test_prune_telemetry_preserves_active_and_latest_resumable_runs(tmp_path: Path) -> None:
    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    now = datetime(2026, 9, 1, 0, 30, tzinfo=timezone(timedelta(hours=1)))
    for run, pipeline, status, step in (
        ("expired", "digest", "completed", "collect"),
        ("recent", "digest", "completed", "collect"),
        ("boundary", "digest", "completed", "collect"),
        ("active", "heartbeat", "running", "collect"),
        ("failed", "digest", "failed", "collect"),
        ("interrupted", "heartbeat", "interrupted", "collect"),
        ("missing-collect", "heartbeat", "failed", "dedup"),
        ("other-pipeline", "other", "failed", "collect"),
    ):
        db.record_pipeline_run(run, pipeline, status, initial_checkpoint=(step, {}))
    db.save_checkpoint("interrupted", "dedup", {})
    db.save_checkpoint("expired", "dedup", {})
    with db.connect() as conn:
        conn.execute("UPDATE pipeline_runs SET started_at = '2026-01-01' WHERE run_id = 'active'")
        conn.execute(
            "UPDATE pipeline_runs SET started_at = '2026-01-02' "
            "WHERE run_id IN ('failed', 'interrupted')"
        )
        conn.execute("UPDATE checkpoints SET created_at = '2026-01-01'")
        for run, age in (("expired", 14.01), ("boundary", 14), ("recent", 13.99)):
            conn.execute(
                "UPDATE checkpoints SET created_at = ? WHERE run_id = ? AND step_name = 'collect'",
                ((now - timedelta(days=age)).isoformat(), run),
            )
        conn.executemany(
            "INSERT INTO traces (run_id, span_name, created_at) VALUES (?, ?, ?)",
            [
                (run, span, (now - timedelta(days=age)).isoformat())
                for run, span, age in (
                    (None, "old anonymous", 90.01),
                    (None, "boundary", 90),
                    ("expired", "recent", 89.99),
                    ("expired", "old completed", 91),
                    ("active", "old active", 91),
                    ("interrupted", "old interrupted", 91),
                )
            ],
        )

    assert db.get_latest_resumable_run()["run_id"] == "interrupted"
    assert db.prune_telemetry(now=now) == {"checkpoints_deleted": 5, "traces_deleted": 3}
    assert set(db.load_checkpoints("interrupted")) == {"collect", "dedup"}
    with db.connect() as conn:
        assert {row[0] for row in conn.execute("SELECT run_id FROM checkpoints")} == {
            "recent", "boundary", "active", "interrupted",
        }
        assert {row[0] for row in conn.execute("SELECT span_name FROM traces")} == {
            "boundary", "recent", "old active",
        }


def test_prune_telemetry_disabled_and_invalid_retention(tmp_path: Path) -> None:
    db = Database(tmp_path / "xclaw.db")
    assert db.prune_telemetry(checkpoint_retention_days=0, trace_retention_days=0) == {
        "checkpoints_deleted": 0, "traces_deleted": 0,
    }
    assert not db.db_path.exists()
    db.init_schema()
    db.record_pipeline_run("old", "digest", "completed", initial_checkpoint=("collect", {}))
    with db.connect() as conn:
        conn.execute("UPDATE checkpoints SET created_at = '2025-01-01'")
        conn.execute("INSERT INTO traces (span_name, created_at) VALUES ('old', '2025-01-01')")
    now = datetime(2026, 9, 1)
    assert db.prune_telemetry(checkpoint_retention_days=0, now=now) == {
        "checkpoints_deleted": 0, "traces_deleted": 1,
    }
    assert db.prune_telemetry(trace_retention_days=0, now=now) == {
        "checkpoints_deleted": 1, "traces_deleted": 0,
    }
    for field in ("checkpoint_retention_days", "trace_retention_days"):
        with pytest.raises(ValueError, match="non-negative"):
            db.prune_telemetry(**{field: -1})
    with pytest.raises(sqlite3.OperationalError, match="Cannot prune a read-only database"):
        Database(db.db_path, read_only=True).prune_telemetry()


def test_checkpoint_update_refreshes_created_at(tmp_path: Path) -> None:
    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    db.record_pipeline_run("resumed", "digest", "running", initial_checkpoint=("collect", {}))
    with db.connect() as conn:
        conn.execute("UPDATE checkpoints SET created_at = '2025-01-01'")
    before = datetime.now(UTC)
    db.save_checkpoint("resumed", "collect", {"collected": True})
    with db.connect() as conn:
        stamp = conn.execute("SELECT created_at FROM checkpoints").fetchone()[0]
    assert datetime.fromisoformat(stamp) >= before
    assert db.load_checkpoints("resumed") == {"collect": {"collected": True}}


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


def test_backup_encryption_round_trip_and_symlink_rejection(tmp_path: Path) -> None:
    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    source = create_workspace_backup(db.db_path, tmp_path / "vault", tmp_path).archive_path
    encrypted = tmp_path / "archive.enc"
    restored = tmp_path / "restored.tar.gz"
    passphrase = uuid4().hex

    assert encrypt_backup_archive(source, encrypted, passphrase) == hashlib.sha256(
        encrypted.read_bytes()
    ).hexdigest()
    assert encrypted.read_bytes() != source.read_bytes()
    assert decrypt_backup_archive(encrypted, restored, passphrase) == hashlib.sha256(
        source.read_bytes()
    ).hexdigest()
    assert restored.read_bytes() == source.read_bytes()
    assert encrypted.stat().st_mode & 0o777 == restored.stat().st_mode & 0o777 == 0o600

    link = tmp_path / "link.tar.gz"
    link.symlink_to(source)
    with pytest.raises(ValueError, match="regular file"):
        encrypt_backup_archive(link, encrypted, passphrase)
    with pytest.raises(ValueError, match="symlink"):
        decrypt_backup_archive(encrypted, link, passphrase)
    with pytest.raises(ValueError, match="10,000"):
        encrypt_backup_archive(source, encrypted, passphrase, iterations=9999)
    with pytest.raises(ValueError, match="non-empty"):
        encrypt_backup_archive(source, encrypted, "  ")


def test_backup_wrong_passphrase_leaves_existing_output(tmp_path: Path) -> None:
    encrypted = tmp_path / "archive.enc"
    # Fixed salted test vector makes the wrong-passphrase padding failure deterministic.
    encrypted.write_bytes(bytes.fromhex(
        "53616c7465645f5fc020035aab4ba4363c63469aa54756ca70b25c25becbf0ec"
    ))
    output = tmp_path / "restored.tar.gz"
    output.write_bytes(b"previous backup")
    with pytest.raises(RuntimeError, match=r"Backup decryption failed \(exit \d+\)"):
        decrypt_backup_archive(encrypted, output, "another.tar.gz")
    assert output.read_bytes() == b"previous backup"
    assert set(tmp_path.iterdir()) == {encrypted, output}


@pytest.fixture
def backup_manifest(tmp_path):
    data = b"verified archive fixture"
    source = tmp_path / "archive.tar.gz"
    source.write_bytes(data)
    encrypted = tmp_path / "archive.enc"
    passphrase = uuid4().hex
    iterations = 12_345
    payload_digest = encrypt_backup_archive(source, encrypted, passphrase, iterations=iterations)
    manifest = {
        "payload_sha256": payload_digest.upper(),
        "plaintext_sha256": hashlib.sha256(data).hexdigest(),
        "pbkdf2_iterations": iterations,
    }
    return encrypted, passphrase, data, manifest


def test_decrypt_verifies_manifest_and_iteration_override(tmp_path, backup_manifest):
    encrypted, passphrase, data, manifest = backup_manifest
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest))
    restored = tmp_path / "restored.tar.gz"
    result = decrypt_backup_archive(encrypted, restored, passphrase, manifest_path=path)
    assert result == manifest["plaintext_sha256"]
    assert restored.read_bytes() == data

    path.write_text(json.dumps({**manifest, "pbkdf2_iterations": 25_000}))
    assert decrypt_backup_archive(
        encrypted, restored, passphrase, manifest_path=path, iterations=12_345,
    ) == result


@pytest.mark.parametrize("bad_iterations", [None, True, "12345", 9999, 2_147_483_648])
def test_decrypt_defaults_with_invalid_manifest_iterations(
    tmp_path, backup_manifest, monkeypatch, bad_iterations,
):
    encrypted, passphrase, _, manifest = backup_manifest
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({**manifest, "pbkdf2_iterations": bad_iterations}))
    crypt = Mock()
    monkeypatch.setattr("xclaw.storage.backup._crypt_backup_archive", crypt)
    decrypt_backup_archive(encrypted, tmp_path / "restored", passphrase, manifest_path=path)
    assert crypt.call_args.args[3] == 200_000


def test_decrypt_rejects_tampered_ciphertext_before_openssl(tmp_path, backup_manifest, monkeypatch):
    encrypted, passphrase, _, manifest = backup_manifest
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest))
    encrypted.write_bytes(encrypted.read_bytes() + b"tampered")
    run = Mock(side_effect=AssertionError("OpenSSL started before checking the manifest"))
    monkeypatch.setattr("xclaw.storage.backup.subprocess.run", run)
    restored = tmp_path / "restored.tar.gz"
    with pytest.raises(ValueError, match="payload_sha256"):
        decrypt_backup_archive(encrypted, restored, passphrase, manifest_path=path)
    run.assert_not_called()
    assert not restored.exists()


def test_decrypt_discards_plaintext_when_manifest_does_not_match(tmp_path, backup_manifest):
    encrypted, passphrase, _, manifest = backup_manifest
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps({**manifest, "plaintext_sha256": "0" * 64}))
    restored = tmp_path / "restored.tar.gz"
    restored.write_bytes(b"original")
    files = set(tmp_path.iterdir())
    with pytest.raises(ValueError, match="plaintext_sha256"):
        decrypt_backup_archive(encrypted, restored, passphrase, manifest_path=path)
    assert restored.read_bytes() == b"original"
    assert set(tmp_path.iterdir()) == files


def test_decrypt_rejects_unsafe_or_invalid_manifest(tmp_path, backup_manifest):
    encrypted, passphrase, _, manifest = backup_manifest
    path = tmp_path / "manifest.json"
    restored = tmp_path / "restored.tar.gz"
    for raw, message in (
        (b" " * (64 * 1024 + 1), "64 KiB"),
        (b"[1]", "JSON object"),
        (b"{invalid", "JSON object"),
        (json.dumps({**manifest, "payload_sha256": "g" * 64}).encode(), "payload_sha256"),
        (json.dumps({**manifest, "plaintext_sha256": "a" * 63}).encode(), "plaintext_sha256"),
    ):
        path.write_bytes(raw)
        with pytest.raises(ValueError, match=message):
            decrypt_backup_archive(encrypted, restored, passphrase, manifest_path=path)
    link = tmp_path / "link.json"
    link.symlink_to(path)
    with pytest.raises(OSError):
        decrypt_backup_archive(encrypted, restored, passphrase, manifest_path=link)
    with pytest.raises(ValueError, match="regular file"):
        decrypt_backup_archive(encrypted, restored, passphrase, manifest_path=tmp_path)
    assert not restored.exists()


def test_git_backup_keeps_one_snapshot_and_restores_from_clone(tmp_path: Path) -> None:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    db = Database(tmp_path / "xclaw.db")
    db.init_schema()
    vault = tmp_path / "vault"
    vault.mkdir()
    backup_dir = tmp_path / "backups"
    passphrase = uuid4().hex
    commits = []

    for version in ("first", "second"):
        (vault / "note.md").write_text(version, encoding="utf-8")
        archive = create_workspace_backup(db.db_path, vault, backup_dir).archive_path
        # Equal mtimes make the filename the tie-breaker. A newer symlink is ignored.
        os.utime(archive, (1, 1))
        (backup_dir / f"xclaw-backup-link-{version}.tar.gz").symlink_to(archive)
        synced = sync_backup_git(backup_dir, remote_url=str(remote), passphrase=passphrase)
        assert synced.archive_path == archive
        assert synced.pushed and synced.encrypted
        commits.append(synced.commit_sha)
        assert subprocess.check_output([
            "git", "-C", str(remote), "rev-list", "--count", "refs/heads/backup",
        ]).strip() == b"1"

    assert commits[0] != commits[1]
    status_path = backup_dir / OFFSITE_STATUS_FILENAME
    status = json.loads(status_path.read_text())
    assert status_path.stat().st_mode & 0o777 == 0o644
    assert status["ok"] is True and status["error"] is None
    assert status["archive_name"] == archive.name
    assert status["archive_size_bytes"] == archive.stat().st_size
    assert status["commit_sha"] == commits[-1]
    assert "remote" not in status

    checkout = tmp_path / "checkout"
    subprocess.run(
        ["git", "clone", "--branch", "backup", str(remote), str(checkout)],
        check=True, capture_output=True,
    )
    manifest = json.loads((checkout / "manifest.json").read_text())
    payload = checkout / "xclaw-backup.tar.gz.enc"
    assert manifest["payload_size_bytes"] == payload.stat().st_size == status["payload_size_bytes"]
    assert hashlib.sha256(payload.read_bytes()).hexdigest() == manifest["payload_sha256"]
    assert manifest["payload_sha256"] == status["payload_sha256"] == synced.payload_sha256
    assert manifest["pbkdf2_iterations"] == 200_000
    assert "xclaw decrypt-backup" in (checkout / "README.md").read_text()
    restored = tmp_path / "restored.tar.gz"
    digest = decrypt_backup_archive(payload, restored, passphrase)
    assert digest == manifest["plaintext_sha256"] == status["plaintext_sha256"]
    assert restored.read_bytes() == archive.read_bytes()


def test_git_backup_validation_dry_run_and_failed_push(tmp_path: Path) -> None:
    archive = tmp_path / "xclaw-backup-example.tar.gz"
    archive.write_bytes(b"sample archive")
    remote = str(tmp_path / "missing.git")
    for branch in ("main", " master "):
        with pytest.raises(ValueError, match="main or master"):
            sync_backup_git(tmp_path, remote_url=remote, branch=branch)
    with pytest.raises(ValueError, match="Invalid backup Git branch"):
        sync_backup_git(tmp_path, remote_url=remote, branch="bad branch", allow_unencrypted=True)
    with pytest.raises(ValueError, match="XCLAW_BACKUP_PASSPHRASE"):
        sync_backup_git(tmp_path, remote_url=remote)

    status_path = tmp_path / OFFSITE_STATUS_FILENAME
    result = sync_backup_git(tmp_path, remote_url="", allow_unencrypted=True, dry_run=True)
    assert result.archive_path == archive
    assert result.dry_run and not result.pushed and not result.encrypted
    assert result.payload_name == "xclaw-backup.tar.gz"
    assert result.payload_sha256 == result.plaintext_sha256
    assert not status_path.exists()

    with pytest.raises(RuntimeError, match=r"Backup Git push failed \(exit \d+\)") as failed:
        sync_backup_git(tmp_path, remote_url=remote, allow_unencrypted=True)
    status = json.loads(status_path.read_text())
    assert status["ok"] is False
    assert status["error"] == str(failed.value)
    assert remote not in str(failed.value)
    assert remote not in status_path.read_text()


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

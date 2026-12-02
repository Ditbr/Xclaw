"""SQLite WAL storage engine with full Xclaw schema and FTS5 indexing."""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from xclaw.models import DocumentRecord, RawItem, RawItemStatus, SourceConfig

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    type TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    enabled_override INTEGER CHECK(enabled_override IN (0, 1)),
    params_json TEXT NOT NULL DEFAULT '{}',
    last_fetched_at TEXT,
    etag TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS clusters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    representative_item_id INTEGER,
    topic_label TEXT,
    item_count INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS raw_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id TEXT NOT NULL,
    source_type TEXT NOT NULL,
    external_id TEXT NOT NULL,
    url TEXT NOT NULL,
    normalized_url TEXT NOT NULL,
    url_hash TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    authors_json TEXT NOT NULL DEFAULT '[]',
    tags_json TEXT NOT NULL DEFAULT '[]',
    extra_json TEXT NOT NULL DEFAULT '{}',
    published_at TEXT,
    fetched_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'new',
    l1_score REAL,
    l1_reason TEXT,
    cluster_id INTEGER REFERENCES clusters(id) ON DELETE SET NULL,
    FOREIGN KEY (source_id) REFERENCES sources(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_raw_items_status ON raw_items(status);
CREATE INDEX IF NOT EXISTS idx_raw_items_source_published
    ON raw_items(source_id, published_at DESC);

CREATE TABLE IF NOT EXISTS documents (
    doc_id TEXT PRIMARY KEY,
    doc_tier TEXT NOT NULL DEFAULT 'note' CHECK(doc_tier IN ('inbox', 'note', 'digest')),
    raw_item_id INTEGER REFERENCES raw_items(id) ON DELETE SET NULL,
    cluster_id INTEGER REFERENCES clusters(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    source_type TEXT NOT NULL,
    source_url TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    body_markdown TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    vault_path TEXT NOT NULL,
    published_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    token_estimate INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE(doc_id, chunk_index)
);

CREATE TABLE IF NOT EXISTS feedback_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id TEXT REFERENCES documents(doc_id) ON DELETE SET NULL,
    raw_item_id INTEGER REFERENCES raw_items(id) ON DELETE SET NULL,
    channel TEXT NOT NULL,
    action TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pipeline_runs (
    run_id TEXT PRIMARY KEY,
    pipeline_type TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    stats_json TEXT NOT NULL DEFAULT '{}',
    error TEXT
);

CREATE TABLE IF NOT EXISTS checkpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES pipeline_runs(run_id) ON DELETE CASCADE,
    step_name TEXT NOT NULL,
    state_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(run_id, step_name)
);

CREATE TABLE IF NOT EXISTS traces (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    span_name TEXT NOT NULL,
    model TEXT,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    latency_ms REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'ok',
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
"""

_HAN_CHAR = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af]")
_INSERT_FTS_CHUNK = """
    INSERT INTO chunks_fts(rowid, content, title, tags)
    SELECT {row}.id, fts_text({row}.content), fts_text({row}.title), fts_text({row}.tags)
"""
_DELETE_FTS_CHUNK = "DELETE FROM chunks_fts WHERE rowid = old.id"


def _fts_text(value: str) -> str:
    return _HAN_CHAR.sub(r" \g<0> ", unicodedata.normalize("NFC", value))


def sanitize_fts_query(raw_query: str) -> str:
    """Interpret user input as literal phrases combined with implicit AND."""
    phrases = []
    for word in raw_query.replace("\0", " ").split():
        term = _fts_text(word)
        # Let unicode61 tokenize the quoted query exactly as it tokenizes the index.
        categories = (unicodedata.category(char) for char in term)
        if any(category[0] in "LN" or category == "Co" for category in categories):
            phrases.append('"' + term.replace('"', '""') + '"')
    return " ".join(phrases)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


def _etag_cache(value: str | None) -> dict[str, dict[str, str]]:
    # The earlier schema also allowed a single unscoped ETag.
    if value and value.startswith("{"):
        return json.loads(value)
    return {}


class Database:
    """SQLite database manager using WAL mode and explicit transactions."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.create_function("fts_text", 1, _fts_text, deterministic=True)
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        """Create tables, indexes, and FTS5 triggers idempotently."""
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)
            conn.execute("BEGIN IMMEDIATE")
            source_columns = {row["name"] for row in conn.execute("PRAGMA table_info(sources)")}
            if "enabled_override" not in source_columns:
                conn.execute(
                    "ALTER TABLE sources ADD COLUMN enabled_override INTEGER "
                    "CHECK(enabled_override IN (0, 1))"
                )
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(documents)")}
            if "doc_tier" not in columns:
                conn.execute(
                    "ALTER TABLE documents ADD COLUMN doc_tier TEXT NOT NULL DEFAULT 'note' "
                    "CHECK(doc_tier IN ('inbox', 'note', 'digest'))"
                )
                conn.execute(
                    """
                    UPDATE documents SET doc_tier = CASE
                        WHEN replace(vault_path, char(92), '/') GLOB 'inbox/*' THEN 'inbox'
                        WHEN replace(vault_path, char(92), '/') GLOB 'digests/*' THEN 'digest'
                        ELSE 'note'
                    END
                    """
                )
            fts = conn.execute(
                "SELECT sql FROM sqlite_master WHERE name = 'chunks_fts'"
            ).fetchone()
            if not fts or "content='chunks'" in fts["sql"]:
                self._rebuild_fts(conn)

    @staticmethod
    def _rebuild_fts(conn: sqlite3.Connection) -> None:
        """Index tokenized text separately while preserving original chunks."""
        for trigger in ("chunks_ai", "chunks_ad", "chunks_au"):
            conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
        conn.execute("DROP TABLE IF EXISTS chunks_fts")
        conn.execute(
            "CREATE VIRTUAL TABLE chunks_fts USING fts5(content, title, tags, tokenize='unicode61')"
        )
        insert_new = _INSERT_FTS_CHUNK.format(row="new")
        conn.execute(f"CREATE TRIGGER chunks_ai AFTER INSERT ON chunks BEGIN {insert_new}; END")
        conn.execute(
            f"CREATE TRIGGER chunks_ad AFTER DELETE ON chunks BEGIN {_DELETE_FTS_CHUNK}; END"
        )
        conn.execute(
            "CREATE TRIGGER chunks_au AFTER UPDATE ON chunks "
            f"BEGIN {_DELETE_FTS_CHUNK}; {insert_new}; END"
        )
        conn.execute(_INSERT_FTS_CHUNK.format(row="chunks") + " FROM chunks")

    def upsert_source(self, source: SourceConfig) -> bool:
        now = _iso(datetime.now(UTC))
        with self.connect() as conn:
            row = conn.execute(
                """
                INSERT INTO sources (id, name, type, enabled, params_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    type = excluded.type,
                    enabled = COALESCE(sources.enabled_override, excluded.enabled),
                    params_json = excluded.params_json,
                    updated_at = excluded.updated_at
                RETURNING enabled
                """,
                (
                    source.id,
                    source.name,
                    source.type.value,
                    1 if source.enabled else 0,
                    json.dumps(source.params, ensure_ascii=False),
                    now,
                ),
            ).fetchone()
            return bool(row["enabled"])

    def set_source_enabled(self, source: SourceConfig, override: bool | None) -> None:
        """Update the local override, or restore the configured default."""
        with self.connect() as conn:
            conn.execute(
                "UPDATE sources SET enabled = ?, enabled_override = ?, updated_at = ? WHERE id = ?",
                (
                    source.enabled if override is None else override,
                    override,
                    _iso(datetime.now(UTC)),
                    source.id,
                ),
            )

    def get_source_etags(self, source_id: str, cache_key: str) -> dict[str, str]:
        with self.connect() as conn:
            row = conn.execute("SELECT etag FROM sources WHERE id = ?", (source_id,)).fetchone()
            return _etag_cache(row["etag"]).get(cache_key, {}) if row else {}

    def mark_source_fetched(
        self,
        source_id: str,
        etag: str | None = None,
        *,
        cache_key: str | None = None,
        repo_etags: dict[str, str | None] | None = None,
    ) -> None:
        now = _iso(datetime.now(UTC))
        with self.connect() as conn:
            if cache_key is not None and repo_etags:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT etag FROM sources WHERE id = ?", (source_id,)
                ).fetchone()
                if row:
                    cache = _etag_cache(row["etag"])
                    scoped = cache.setdefault(cache_key, {})
                    for repo, new_tag in repo_etags.items():
                        if new_tag:
                            scoped[repo] = new_tag
                        else:
                            scoped.pop(repo, None)
                    etag = json.dumps(cache)
            conn.execute(
                """
                UPDATE sources
                SET last_fetched_at = ?, etag = COALESCE(?, etag), updated_at = ?
                WHERE id = ?
                """,
                (now, etag, now, source_id),
            )

    def insert_raw_item(self, item: RawItem) -> tuple[int | None, bool]:
        """Insert a RawItem idempotently using url_hash.

        Returns:
            (row_id, inserted): row_id is the DB primary key (existing or new);
            inserted is True only if a new row was created.
        """
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO raw_items (
                    source_id, source_type, external_id, url, normalized_url, url_hash,
                    title, summary, content, authors_json, tags_json, extra_json,
                    published_at, fetched_at, status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item.source_id,
                    item.source_type.value,
                    item.external_id,
                    item.url,
                    item.normalized_url,
                    item.url_hash,
                    item.title,
                    item.summary,
                    item.content,
                    json.dumps(item.authors, ensure_ascii=False),
                    json.dumps(item.tags, ensure_ascii=False),
                    json.dumps(item.extra, ensure_ascii=False),
                    _iso(item.published_at),
                    _iso(item.fetched_at),
                    RawItemStatus.NEW.value,
                ),
            )
            if cur.rowcount == 1:
                return int(cur.lastrowid), True
            existing = conn.execute(
                "SELECT id FROM raw_items WHERE url_hash = ?",
                (item.url_hash,),
            ).fetchone()
            return (int(existing["id"]) if existing else None), False

    def get_inbox_metadata(self, raw_item_id: int) -> dict[str, Any]:
        """Return the persisted fields used to locate a duplicate item's Markdown file."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT title, published_at, fetched_at FROM raw_items WHERE id = ?",
                (raw_item_id,),
            ).fetchone()
        return {
            "title": row["title"],
            "published_at": datetime.fromisoformat(row["published_at"])
            if row["published_at"]
            else None,
            "fetched_at": datetime.fromisoformat(row["fetched_at"]),
        }

    def has_document(self, doc_id: str) -> bool:
        with self.connect() as conn:
            return conn.execute(
                "SELECT 1 FROM documents WHERE doc_id = ?", (doc_id,)
            ).fetchone() is not None

    def upsert_document_with_chunks(
        self, doc: DocumentRecord, chunks: list[str]
    ) -> None:
        """Persist a DocumentRecord and replace its searchable FTS5 chunks."""
        now = _iso(datetime.now(UTC))
        tags_str = " ".join(doc.tags)
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO documents (
                    doc_id, raw_item_id, cluster_id, title, source_type, source_url,
                    summary, body_markdown, tags_json, vault_path, published_at, created_at,
                    doc_tier
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(doc_id) DO UPDATE SET
                    title = excluded.title,
                    summary = excluded.summary,
                    body_markdown = excluded.body_markdown,
                    tags_json = excluded.tags_json,
                    vault_path = excluded.vault_path,
                    doc_tier = excluded.doc_tier
                """,
                (
                    doc.doc_id,
                    doc.raw_item_id,
                    doc.cluster_id,
                    doc.title,
                    doc.source_type.value,
                    doc.source_url,
                    doc.summary,
                    doc.body_markdown,
                    json.dumps(doc.tags, ensure_ascii=False),
                    doc.vault_path,
                    _iso(doc.published_at),
                    _iso(doc.created_at),
                    doc.doc_tier.value,
                ),
            )
            conn.execute("DELETE FROM chunks WHERE doc_id = ?", (doc.doc_id,))
            for idx, chunk_text in enumerate(chunks):
                conn.execute(
                    """
                    INSERT INTO chunks (
                        doc_id, chunk_index, title, tags, content, token_estimate, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        doc.doc_id,
                        idx,
                        doc.title,
                        tags_str,
                        chunk_text,
                        max(1, len(chunk_text) // 4),
                        now,
                    ),
                )

    def search_fts(
        self, query: str, limit: int = 5, *, include_inbox: bool = False
    ) -> list[dict[str, Any]]:
        """Run BM25 full-text search over notes and digests by default."""
        match = sanitize_fts_query(query)
        if not match:
            return []
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    c.doc_id,
                    c.chunk_index,
                    c.title,
                    c.content,
                    d.source_url,
                    d.vault_path,
                    bm25(chunks_fts) AS rank
                FROM chunks_fts
                JOIN chunks c ON c.id = chunks_fts.rowid
                JOIN documents d ON d.doc_id = c.doc_id
                WHERE chunks_fts MATCH ?
                  AND (? OR d.doc_tier != 'inbox')
                ORDER BY rank
                LIMIT ?
                """,
                (match, include_inbox, limit),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_document(self, doc_id: str, *, include_inbox: bool = False) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT doc_id, doc_tier, title, source_url, summary, body_markdown, vault_path
                FROM documents WHERE doc_id = ? AND (? OR doc_tier != 'inbox')
                """,
                (doc_id, include_inbox),
            ).fetchone()
            return dict(row) if row else None

    def record_trace(
        self,
        *,
        run_id: str | None,
        span_name: str,
        model: str,
        latency_ms: float,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cost_usd: float = 0.0,
        status: str = "ok",
        metadata: dict[str, Any],
    ) -> None:
        """Record metrics for a provider call."""
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO traces (
                    run_id, span_name, model, prompt_tokens, completion_tokens, cost_usd,
                    latency_ms, status, meta_json, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id, span_name, model, prompt_tokens, completion_tokens, cost_usd,
                    latency_ms, status, json.dumps(metadata), _iso(datetime.now(UTC)),
                ),
            )

    def record_pipeline_run(
        self,
        run_id: str,
        pipeline_type: str,
        status: str,
        stats: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        now = _iso(datetime.now(UTC))
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO pipeline_runs (
                    run_id, pipeline_type, status, started_at, finished_at, stats_json, error
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    status = excluded.status,
                    finished_at = excluded.finished_at,
                    stats_json = excluded.stats_json,
                    error = excluded.error
                """,
                (
                    run_id,
                    pipeline_type,
                    status,
                    now,
                    now if status in {"completed", "completed_with_errors", "failed"} else None,
                    json.dumps(stats or {}, ensure_ascii=False),
                    error,
                ),
            )

    def list_recent_items(self, limit: int = 10) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, source_id, source_type, title, url, published_at, fetched_at, status
                FROM raw_items
                ORDER BY COALESCE(published_at, fetched_at) DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_stats(self) -> dict[str, Any]:
        with self.connect() as conn:
            sources_count = conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0]
            raw_total = conn.execute("SELECT COUNT(*) FROM raw_items").fetchone()[0]
            docs_total = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
            chunks_total = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            runs_total = conn.execute("SELECT COUNT(*) FROM pipeline_runs").fetchone()[0]
            by_source = conn.execute(
                """
                SELECT s.id, s.name, s.type, s.last_fetched_at, COUNT(r.id) AS item_count
                FROM sources s
                LEFT JOIN raw_items r ON r.source_id = s.id
                GROUP BY s.id
                ORDER BY s.id
                """
            ).fetchall()
            return {
                "sources_count": sources_count,
                "raw_items_count": raw_total,
                "documents_count": docs_total,
                "chunks_count": chunks_total,
                "pipeline_runs_count": runs_total,
                "by_source": [dict(row) for row in by_source],
            }

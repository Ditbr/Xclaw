"""SQLite WAL storage engine with full Xclaw schema and FTS5 indexing."""

from __future__ import annotations

import json
import re
import sqlite3
import struct
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from math import fsum, hypot, isfinite
from pathlib import Path
from typing import Any, Literal, TypedDict
from uuid import uuid4

from xclaw.models import (
    MANUAL_SOURCE_ID,
    DocumentRecord,
    DocumentTier,
    RawItem,
    RawItemStatus,
    SourceConfig,
    compute_url_hash,
)

_RAW_EMBEDDINGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_item_embeddings (
    raw_item_id INTEGER NOT NULL REFERENCES raw_items(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL CHECK(dim > 0),
    vector_blob BLOB NOT NULL CHECK(length(vector_blob) = 8 * dim),
    created_at TEXT NOT NULL,
    PRIMARY KEY (raw_item_id, model)
);
"""

_CHUNK_EMBEDDINGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS chunk_embeddings (
    chunk_id INTEGER NOT NULL REFERENCES chunks(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL CHECK(dim > 0),
    vector_blob BLOB NOT NULL CHECK(length(vector_blob) = 4 * dim),
    created_at TEXT NOT NULL,
    PRIMARY KEY (chunk_id, model)
);
CREATE INDEX IF NOT EXISTS idx_chunk_embeddings_model ON chunk_embeddings(model, chunk_id);
"""

_WATCH_JOBS_SCHEMA = """
CREATE TABLE IF NOT EXISTS watch_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('reminder', 'watch')),
    title TEXT NOT NULL,
    query_or_message TEXT NOT NULL,
    schedule_kind TEXT NOT NULL CHECK(schedule_kind IN ('once', 'daily', 'weekly', 'monthly')),
    schedule_value TEXT NOT NULL,
    timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
    enabled INTEGER NOT NULL DEFAULT 1,
    next_run_at TEXT NOT NULL,
    last_run_at TEXT,
    created_at TEXT NOT NULL,
    created_by TEXT,
    owner_label TEXT
);
"""
_WATCH_JOBS_DUE_INDEX = """
CREATE INDEX IF NOT EXISTS idx_watch_jobs_due ON watch_jobs(enabled, next_run_at);
"""
_WATCH_JOB_OWNERSHIP_COLUMNS = ("created_by", "owner_label")
_APP_SETTINGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""
_ONEBOT_REQUESTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS onebot_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_type TEXT NOT NULL CHECK(request_type IN ('friend', 'doubt_friend', 'group')),
    sub_type TEXT NOT NULL,
    user_id TEXT NOT NULL,
    nickname TEXT NOT NULL,
    group_id TEXT NOT NULL,
    comment TEXT NOT NULL,
    flag TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'approved', 'rejected')),
    remark TEXT NOT NULL DEFAULT '',
    handled_by TEXT,
    created_at TEXT NOT NULL,
    handled_at TEXT,
    claim_token TEXT,
    claim_until TEXT
);
"""
_ONEBOT_REQUEST_FIELDS = (
    "id, request_type, sub_type, user_id, nickname, group_id, comment, flag, "
    "status, remark, handled_by, created_at, handled_at"
)
_ONEBOT_HOLIDAYS_SCHEMA = """
CREATE TABLE IF NOT EXISTS onebot_holiday_dispatches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL,
    target_kind TEXT NOT NULL CHECK(target_kind IN ('group', 'private')),
    target_id TEXT NOT NULL,
    holiday_key TEXT NOT NULL,
    holiday_name TEXT NOT NULL,
    holiday_date TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('sent', 'failed', 'skipped')),
    attempt_count INTEGER NOT NULL DEFAULT 1,
    message_preview TEXT NOT NULL DEFAULT '',
    error_summary TEXT NOT NULL DEFAULT '',
    dispatched_at TEXT NOT NULL,
    UNIQUE(chat_id, holiday_key, holiday_date)
);
CREATE INDEX IF NOT EXISTS idx_onebot_holiday_dispatches_date
    ON onebot_holiday_dispatches(holiday_date DESC, id DESC);

CREATE TABLE IF NOT EXISTS onebot_holiday_dispatch_claims (
    chat_id TEXT NOT NULL,
    holiday_key TEXT NOT NULL,
    holiday_date TEXT NOT NULL,
    token TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY(chat_id, holiday_key, holiday_date)
);
"""
OneBotRequestStatus = Literal["pending", "approved", "rejected"]
PendingReplyStatus = Literal[
    "pending", "processing", "delivered", "superseded", "expired", "cancelled", "failed"
]
PENDING_REPLY_STATUSES = (
    "pending", "processing", "delivered", "superseded", "expired", "cancelled", "failed",
)


class NewOneBotRequest(TypedDict):
    request_type: Literal["friend", "doubt_friend", "group"]
    sub_type: str
    user_id: str
    nickname: str
    group_id: str
    comment: str
    flag: str


def _load_sqlite_vec(conn: sqlite3.Connection) -> bool:
    """Load sqlite-vec C extension when installed and supported by sqlite3."""
    if not hasattr(conn, "enable_load_extension"):
        return False
    try:
        import sqlite_vec
    except ImportError:
        return False
    try:
        conn.enable_load_extension(True)
    except sqlite3.Error:
        return False
    try:
        sqlite_vec.load(conn)
        return True
    except (sqlite3.Error, OSError):
        return False
    finally:
        conn.enable_load_extension(False)


def _pack_chunk_vector(vector: Sequence[float]) -> bytes:
    vector_format = f"<{len(vector)}f"
    try:
        blob = struct.pack(vector_format, *vector)
    except OverflowError as error:
        raise ValueError("Chunk embedding must fit in float32") from error
    values = struct.unpack(vector_format, blob)
    if not any(values) or not all(isfinite(value) for value in values):
        raise ValueError("Chunk embedding must contain finite, nonzero float32 data")
    return blob


def _cosine_distance(left: Sequence[float], right: Sequence[float]) -> float:
    left_norm = hypot(*left)
    right_norm = hypot(*right)
    if left_norm == 0.0 or right_norm == 0.0:
        return 1.0
    sim = fsum(a * b for a, b in zip(left, right, strict=True)) / (left_norm * right_norm)
    return max(0.0, 1.0 - min(1.0, sim))

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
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

CREATE TABLE IF NOT EXISTS custom_sources (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    type TEXT NOT NULL CHECK(type IN ('rss', 'github_releases')),
    params_json TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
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
    l1_relevance INTEGER,
    l1_novelty INTEGER,
    l1_tags_json TEXT,
    l1_scored_at TEXT,
    cluster_id INTEGER REFERENCES clusters(id) ON DELETE SET NULL,
    FOREIGN KEY (source_id) REFERENCES sources(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_raw_items_status ON raw_items(status);
CREATE INDEX IF NOT EXISTS idx_raw_items_source_published
    ON raw_items(source_id, published_at DESC);
CREATE INDEX IF NOT EXISTS idx_raw_items_source_external ON raw_items(source_id, external_id);
CREATE INDEX IF NOT EXISTS idx_raw_items_unscored
    ON raw_items(id) WHERE status = 'new' AND l1_score IS NULL;
CREATE INDEX IF NOT EXISTS idx_raw_items_l2_queue
    ON raw_items(l1_score DESC, id DESC) WHERE status = 'new' AND l1_score IS NOT NULL;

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
CREATE INDEX IF NOT EXISTS idx_documents_url ON documents(source_url);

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
""" + _CHUNK_EMBEDDINGS_SCHEMA + """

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
CREATE INDEX IF NOT EXISTS idx_checkpoints_created_at ON checkpoints(created_at);

CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_messages_chat_id ON chat_messages(chat_id, id DESC);

CREATE TABLE IF NOT EXISTS qq_group_members (
    group_openid TEXT NOT NULL,
    member_openid TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    observed_name TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (group_openid, member_openid)
);

CREATE TABLE IF NOT EXISTS user_memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_key TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_user_memories_scope ON user_memories(scope_key, id DESC);

""" + _APP_SETTINGS_SCHEMA + _ONEBOT_REQUESTS_SCHEMA + _ONEBOT_HOLIDAYS_SCHEMA + """

CREATE TABLE IF NOT EXISTS pending_replies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    message_id TEXT NOT NULL UNIQUE,
    sender_open_id TEXT NOT NULL DEFAULT '',
    sender_name TEXT NOT NULL DEFAULT '',
    reply_meta_json TEXT NOT NULL DEFAULT '{}',
    kind TEXT NOT NULL DEFAULT 'agent',
    question_text TEXT NOT NULL,
    error_type TEXT NOT NULL DEFAULT '',
    error_summary TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    next_retry_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    delivered_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_pending_replies_due
    ON pending_replies(status, next_retry_at);
CREATE INDEX IF NOT EXISTS idx_pending_replies_chat
    ON pending_replies(chat_id, sender_open_id, status);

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
CREATE INDEX IF NOT EXISTS idx_traces_created_at ON traces(created_at);
CREATE INDEX IF NOT EXISTS idx_traces_run_id ON traces(run_id);
""" + _RAW_EMBEDDINGS_SCHEMA + _WATCH_JOBS_SCHEMA + _WATCH_JOBS_DUE_INDEX

_LATEST_RESUMABLE_RUN = """
    FROM pipeline_runs AS runs
    WHERE pipeline_type IN ('digest', 'heartbeat')
      AND status IN ('running', 'failed', 'interrupted')
      AND EXISTS (
          SELECT 1 FROM checkpoints
          WHERE run_id = runs.run_id AND step_name = 'collect'
      )
    ORDER BY started_at DESC, rowid DESC LIMIT 1
"""

_INSERT_CHAT_MESSAGE = """
    INSERT INTO chat_messages (chat_id, role, content, created_at) VALUES (?, ?, ?, ?)
"""

_HAN_CHAR = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U000323af]")
_INSERT_FTS_CHUNK = """
    INSERT INTO chunks_fts(rowid, content, title, tags)
    SELECT {row}.id, fts_text({row}.content), fts_text({row}.title), fts_text({row}.tags)
"""
_DELETE_FTS_CHUNK = "DELETE FROM chunks_fts WHERE rowid = old.id"


def _fts_text(value: str) -> str:
    return _HAN_CHAR.sub(r" \g<0> ", unicodedata.normalize("NFC", value))


def sanitize_fts_query(raw_query: str, *, match_any: bool = False) -> str:
    """Quote literal phrases and build a relaxed query only for multiple terms."""
    phrases = []
    for word in raw_query.replace("\0", " ").split():
        term = _fts_text(word)
        # Let unicode61 tokenize the quoted query exactly as it tokenizes the index.
        categories = (unicodedata.category(char) for char in term)
        if any(category[0] in "LN" or category == "Co" for category in categories):
            phrases.append('"' + term.replace('"', '""') + '"')
    if match_any:
        phrases = list(dict.fromkeys(phrases))
        return " OR ".join(phrases) if len(phrases) > 1 else ""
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


def raw_item_from_row(row: Mapping[str, Any]) -> RawItem:
    """Restore a raw item, including metadata stored in SQLite JSON columns."""
    return RawItem.model_validate(
        {
            **row,
            "authors": json.loads(row["authors_json"]),
            "tags": json.loads(row["tags_json"]),
            "extra": json.loads(row["extra_json"]),
        }
    )


def _document_from_row(row: sqlite3.Row | None) -> DocumentRecord | None:
    if row is None:
        return None
    return DocumentRecord.model_validate({**dict(row), "tags": json.loads(row["tags_json"])})


class Database:
    """SQLite database manager using WAL mode and explicit transactions."""

    def __init__(self, db_path: Path, *, read_only: bool = False) -> None:
        self.db_path = db_path
        self._read_only = read_only
        if not read_only:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def connect(self, *, timeout: float = 5.0) -> Iterator[sqlite3.Connection]:
        path = self.db_path.resolve().as_uri() + "?mode=ro" if self._read_only else self.db_path
        conn = sqlite3.connect(path, timeout=timeout, uri=self._read_only)
        try:
            conn.row_factory = sqlite3.Row
            conn.create_function("fts_text", 1, _fts_text, deterministic=True)
            conn.create_function("qq_name_key", 1, str.lower, deterministic=True)
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute("PRAGMA cache_size = -2000;")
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
            raw_columns = {row["name"] for row in conn.execute("PRAGMA table_info(raw_items)")}
            for name, kind in (
                ("l1_relevance", "INTEGER"), ("l1_novelty", "INTEGER"), ("l1_tags_json", "TEXT"),
                ("l1_scored_at", "TEXT"),
            ):
                if name not in raw_columns:
                    conn.execute(f"ALTER TABLE raw_items ADD COLUMN {name} {kind}")
            self._migrate_raw_embeddings(conn)
            self._migrate_watch_jobs(conn)
            member_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(qq_group_members)")
            }
            if "observed_name" not in member_columns:
                conn.execute(
                    "ALTER TABLE qq_group_members ADD COLUMN observed_name TEXT NOT NULL DEFAULT ''"
                )
            feedback_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(feedback_events)")
            }
            if "event_key" not in feedback_columns:
                conn.execute("ALTER TABLE feedback_events ADD COLUMN event_key TEXT")
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_feedback_event_key "
                "ON feedback_events(channel, event_key)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_feedback_doc_action "
                "ON feedback_events(doc_id, action)"
            )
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

    def checkpoint_wal(
        self, mode: Literal["PASSIVE", "FULL", "RESTART", "TRUNCATE"] = "TRUNCATE"
    ) -> dict[str, int]:
        if mode not in {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}:
            raise ValueError("Invalid WAL checkpoint mode")
        if self._read_only:
            raise sqlite3.OperationalError("Cannot checkpoint a read-only database")
        with self.connect() as conn:
            row = conn.execute(f"PRAGMA wal_checkpoint({mode})").fetchone()
        return {"busy": int(row[0]), "log_frames": int(row[1]), "checkpointed_frames": int(row[2])}

    @staticmethod
    def _migrate_raw_embeddings(conn: sqlite3.Connection) -> None:
        primary_key = {
            row["name"] for row in conn.execute("PRAGMA table_info(raw_item_embeddings)")
            if row["pk"]
        }
        if primary_key == {"raw_item_id"}:
            conn.execute("ALTER TABLE raw_item_embeddings RENAME TO raw_item_embeddings_legacy")
            conn.execute(_RAW_EMBEDDINGS_SCHEMA)
            conn.execute(
                """
                INSERT INTO raw_item_embeddings (raw_item_id, model, dim, vector_blob, created_at)
                SELECT raw_item_id, model, dim, vector_blob, created_at
                FROM raw_item_embeddings_legacy
                """
            )
            conn.execute("DROP TABLE raw_item_embeddings_legacy")

    @staticmethod
    def _migrate_watch_jobs(conn: sqlite3.Connection) -> None:
        table = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'watch_jobs'"
        ).fetchone()
        if table is None:
            return

        if "monthly" not in table["sql"].lower():
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(watch_jobs)")}
            ownership = ", ".join(
                name if name in columns else "NULL" for name in _WATCH_JOB_OWNERSHIP_COLUMNS
            )
            conn.execute("ALTER TABLE watch_jobs RENAME TO watch_jobs_legacy")
            conn.execute(_WATCH_JOBS_SCHEMA)
            conn.execute(f"""
                INSERT INTO watch_jobs (
                    id, chat_id, kind, title, query_or_message, schedule_kind, schedule_value,
                    timezone, enabled, next_run_at, last_run_at, created_at, created_by, owner_label
                )
                SELECT id, chat_id, kind, title, query_or_message, schedule_kind, schedule_value,
                       timezone, enabled, next_run_at, last_run_at, created_at, {ownership}
                FROM watch_jobs_legacy
            """)
            # Keep the original high-water mark even if the highest IDs were deleted.
            conn.execute("DELETE FROM sqlite_sequence WHERE name = 'watch_jobs'")
            conn.execute(
                "INSERT INTO sqlite_sequence (name, seq) "
                "SELECT 'watch_jobs', seq FROM sqlite_sequence WHERE name = 'watch_jobs_legacy'"
            )
            conn.execute("DROP TABLE watch_jobs_legacy")
            conn.execute(_WATCH_JOBS_DUE_INDEX)
        Database._ensure_watch_job_ownership_columns(conn)

    @staticmethod
    def _ensure_watch_job_ownership_columns(conn: sqlite3.Connection) -> bool:
        """Add ownership columns even when a legacy workspace is opened without init_schema."""
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(watch_jobs)")}
        if not columns:
            return False
        for name in _WATCH_JOB_OWNERSHIP_COLUMNS:
            if name not in columns:
                conn.execute(f"ALTER TABLE watch_jobs ADD COLUMN {name} TEXT")
        return True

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
        with self.connect() as conn:
            return self._upsert_source(conn, source)

    @staticmethod
    def _upsert_source(conn: sqlite3.Connection, source: SourceConfig) -> bool:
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
                _iso(datetime.now(UTC)),
            ),
        ).fetchone()
        return bool(row["enabled"])

    def upsert_custom_source(self, source: SourceConfig) -> None:
        now = _iso(datetime.now(UTC))
        params = json.dumps(source.params, ensure_ascii=False)
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT 1 FROM custom_sources WHERE id = ?", (source.id,)
            ).fetchone()
            conn.execute(
                """
                INSERT INTO custom_sources (id, name, type, params_json, enabled, created_at,
                                            updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    type = excluded.type,
                    params_json = excluded.params_json,
                    enabled = excluded.enabled,
                    updated_at = excluded.updated_at
                """,
                (source.id, source.name, source.type.value, params, source.enabled, now, now),
            )
            if existing is None:
                # Discard the disabling override left behind by deletion.
                conn.execute(
                    "UPDATE sources SET enabled_override = NULL WHERE id = ?", (source.id,)
                )
            self._upsert_source(conn, source)

    def list_custom_sources(self) -> list[SourceConfig]:
        with self.connect() as conn:
            return [
                SourceConfig(
                    id=row["id"], name=row["name"], type=row["type"],
                    params=json.loads(row["params_json"]), enabled=bool(row["enabled"]),
                )
                for row in conn.execute("SELECT * FROM custom_sources ORDER BY id")
            ]

    def delete_custom_source(self, source_id: str) -> bool:
        with self.connect() as conn:
            deleted = conn.execute(
                "DELETE FROM custom_sources WHERE id = ?", (source_id,)
            ).rowcount
            if deleted:
                conn.execute(
                    "UPDATE sources SET enabled = 0, enabled_override = 0, updated_at = ? "
                    "WHERE id = ?",
                    (_iso(datetime.now(UTC)), source_id),
                )
            return bool(deleted)

    def get_source_enabled_overrides(self) -> dict[str, bool]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, enabled_override FROM sources WHERE enabled_override IS NOT NULL"
            )
            return {row["id"]: bool(row["enabled_override"]) for row in rows}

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

    def insert_raw_item(
        self, item: RawItem, *, dedup_external_id: bool = False
    ) -> tuple[int | None, bool]:
        """Insert a RawItem idempotently using url_hash.

        When requested, also treat the source and external ID as a deduplication key.

        Returns:
            (row_id, inserted): row_id is the DB primary key (existing or new);
            inserted is True only if a new row was created.
        """
        with self.connect() as conn:
            if dedup_external_id:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT id FROM raw_items WHERE source_id = ? AND external_id = ? "
                    "ORDER BY id LIMIT 1",
                    (item.source_id, item.external_id),
                ).fetchone()
                if existing is not None:
                    return int(existing["id"]), False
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

    def find_raw_item_url(self, source_id: str, external_id: str) -> str | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT normalized_url FROM raw_items WHERE source_id = ? AND external_id = ? "
                "ORDER BY id LIMIT 1",
                (source_id, external_id),
            ).fetchone()
            return row["normalized_url"] if row else None

    def list_raw_items(
        self,
        *,
        status: RawItemStatus | None = None,
        item_ids: list[int] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if item_ids is not None:
            if not item_ids:
                return []
            clauses.append(f"id IN ({','.join('?' for _ in item_ids)})")
            params.extend(item_ids)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM raw_items{where} ORDER BY id LIMIT ?",
                (*params, -1 if limit is None else limit),
            )
            return [dict(row) for row in rows]

    def get_raw_embeddings(self, item_ids: list[int], model: str) -> dict[int, tuple[float, ...]]:
        if not item_ids:
            return {}
        placeholders = ",".join("?" for _ in item_ids)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT raw_item_id, dim, vector_blob FROM raw_item_embeddings
                WHERE model = ? AND raw_item_id IN ({placeholders})
                """,
                (model, *item_ids),
            )
            return {
                row["raw_item_id"]: struct.unpack(f"<{row['dim']}d", row["vector_blob"])
                for row in rows
            }

    def save_raw_embeddings(self, model: str, vectors: dict[int, list[float]]) -> None:
        now = _iso(datetime.now(UTC))
        with self.connect() as conn:
            conn.executemany(
                """
                INSERT INTO raw_item_embeddings (raw_item_id, model, dim, vector_blob, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(raw_item_id, model) DO UPDATE SET dim = excluded.dim,
                    vector_blob = excluded.vector_blob, created_at = excluded.created_at
                """,
                (
                    (item_id, model, len(vector), struct.pack(f"<{len(vector)}d", *vector), now)
                    for item_id, vector in vectors.items()
                ),
            )

    @staticmethod
    def recent_cluster_embeddings(
        conn: sqlite3.Connection, model: str, cutoff: datetime
    ) -> list[tuple[int, tuple[float, ...]]]:
        rows = conn.execute(
            """
            SELECT clusters.id, embeddings.dim, embeddings.vector_blob
            FROM clusters
            JOIN raw_item_embeddings embeddings
              ON embeddings.raw_item_id = clusters.representative_item_id
            WHERE clusters.created_at >= ? AND embeddings.model = ?
            ORDER BY clusters.id
            """,
            (_iso(cutoff), model),
        )
        return [
            (row["id"], struct.unpack(f"<{row['dim']}d", row["vector_blob"])) for row in rows
        ]

    @staticmethod
    def pending_cluster_representative(
        conn: sqlite3.Connection, cluster_id: int
    ) -> dict[str, Any] | None:
        row = conn.execute(
            """
            SELECT raw_items.id, raw_items.source_type, raw_items.content FROM clusters
            JOIN raw_items ON raw_items.id = clusters.representative_item_id
            WHERE clusters.id = ? AND raw_items.status = 'new' AND raw_items.l1_score IS NULL
            """,
            (cluster_id,),
        ).fetchone()
        return dict(row) if row else None

    @staticmethod
    def assign_raw_cluster(
        conn: sqlite3.Connection, item_id: int, cluster_id: int | None, now: datetime,
        *, replace_representative: int | None = None,
    ) -> int:
        """Assign an eligible item inside the caller's write transaction."""
        if cluster_id is None:
            cluster_id = conn.execute(
                "INSERT INTO clusters (representative_item_id, created_at) VALUES (?, ?)",
                (item_id, _iso(now)),
            ).lastrowid
            status = RawItemStatus.NEW
        else:
            conn.execute(
                "UPDATE clusters SET item_count = item_count + 1 WHERE id = ?", (cluster_id,)
            )
            status = RawItemStatus.DEDUPED
            if replace_representative is not None:
                conn.execute(
                    "UPDATE raw_items SET status = 'deduped' WHERE id = ?",
                    (replace_representative,),
                )
                conn.execute(
                    "UPDATE clusters SET representative_item_id = ? WHERE id = ?",
                    (item_id, cluster_id),
                )
                status = RawItemStatus.NEW
        conn.execute(
            "UPDATE raw_items SET cluster_id = ?, status = ? WHERE id = ?",
            (cluster_id, status, item_id),
        )
        return int(cluster_id)

    def list_triage_representatives(self, cluster_ids: list[int]) -> list[dict[str, Any]]:
        if not cluster_ids:
            return []
        placeholders = ",".join("?" for _ in cluster_ids)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT raw_items.* FROM clusters
                JOIN raw_items ON raw_items.id = clusters.representative_item_id
                WHERE clusters.id IN ({placeholders})
                  AND raw_items.status IN ('new', 'filtered', 'failed')
                ORDER BY clusters.id
                """,
                cluster_ids,
            )
            return [dict(row) for row in rows]

    def reset_failed_raw_items(self) -> int:
        if self._read_only:
            raise sqlite3.OperationalError("Cannot reset failed items in a read-only database")
        with self.connect() as conn:
            return conn.execute("""
                UPDATE raw_items SET status = 'new', l1_score = NULL, l1_reason = NULL,
                    l1_relevance = NULL, l1_novelty = NULL, l1_tags_json = NULL, l1_scored_at = NULL
                WHERE status = 'failed'
            """).rowcount

    def list_unscored_raw_items(self, *, limit: int | None = None) -> list[dict[str, Any]]:
        """Read the new-item budget independently of the pending L2 queue."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM raw_items WHERE status = 'new' AND l1_score IS NULL "
                "AND source_id != ? "
                "ORDER BY id LIMIT ?",
                (MANUAL_SOURCE_ID, -1 if limit is None else limit),
            )
            return [dict(row) for row in rows]

    def list_l2_candidates(
        self, *, min_score: float, cutoff: datetime, limit: int
    ) -> list[dict[str, Any]]:
        """Rank active scored representatives and leave expired scores in storage."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT raw_items.* FROM raw_items
                JOIN clusters ON clusters.id = raw_items.cluster_id
                             AND clusters.representative_item_id = raw_items.id
                WHERE raw_items.status = 'new' AND raw_items.l1_score >= ?
                  AND COALESCE(raw_items.l1_scored_at, raw_items.fetched_at) >= ?
                ORDER BY raw_items.l1_score DESC, raw_items.id DESC LIMIT ?
                """,
                (min_score, _iso(cutoff), limit),
            )
            return [dict(row) for row in rows]

    def recent_feedback_examples(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                WITH recent AS (
                    SELECT feedback_events.action,
                           COALESCE(documents.title, raw_items.title, '') AS title,
                           feedback_events.note,
                           ROW_NUMBER() OVER (
                               PARTITION BY feedback_events.action
                               ORDER BY feedback_events.created_at DESC, feedback_events.id DESC
                           ) AS position
                    FROM feedback_events
                    LEFT JOIN documents ON documents.doc_id = feedback_events.doc_id
                    LEFT JOIN raw_items ON raw_items.id = feedback_events.raw_item_id
                    WHERE feedback_events.action IN ('like', 'dislike')
                )
                SELECT action, title, note FROM recent WHERE position <= 5
                ORDER BY action, position
                """
            )
            return [dict(row) for row in rows]

    def save_triage_result(
        self,
        item_id: int,
        *,
        status: RawItemStatus,
        score: float | None,
        reason: str,
        relevance: int | None = None,
        novelty: int | None = None,
        tags: list[str] | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE raw_items SET status = ?, l1_score = ?, l1_reason = ?, l1_relevance = ?,
                    l1_novelty = ?, l1_tags_json = ?, l1_scored_at = ?
                WHERE id = ? AND status = 'new' AND l1_score IS NULL
                """,
                (
                    status, score, reason, relevance, novelty,
                    json.dumps(tags or [], ensure_ascii=False),
                    _iso(datetime.now(UTC)) if score is not None else None, item_id,
                ),
            )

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

    def has_document(self, doc_id: str, *, timeout: float = 5.0) -> bool:
        with self.connect(timeout=timeout) as conn:
            return conn.execute(
                "SELECT 1 FROM documents WHERE doc_id = ?", (doc_id,)
            ).fetchone() is not None

    def upsert_document_with_chunks(
        self, doc: DocumentRecord, chunks: list[str], *, keep_existing: bool = False
    ) -> None:
        """Persist a DocumentRecord and replace its searchable FTS5 chunks."""
        now = _iso(datetime.now(UTC))
        tags_str = " ".join(doc.tags)
        with self.connect() as conn:
            if keep_existing:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute(
                    "SELECT 1 FROM documents WHERE doc_id = ?", (doc.doc_id,)
                ).fetchone():
                    return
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
                    str(doc.source_type),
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
        self,
        query: str,
        limit: int = 5,
        *,
        include_inbox: bool = False,
        doc_tier: DocumentTier | None = None,
        distinct_documents: bool = False,
        match_any: bool = False,
    ) -> list[dict[str, Any]]:
        """Run BM25 with literal AND by default, or literal OR for fallback."""
        match = sanitize_fts_query(query, match_any=match_any)
        if not match:
            return []
        query_sql = """
                SELECT
                    c.id AS chunk_id,
                    c.doc_id AS doc_id,
                    c.chunk_index AS chunk_index,
                    c.title,
                    c.content,
                    d.doc_tier,
                    d.source_url,
                    d.vault_path,
                    d.published_at,
                    d.created_at,
                    bm25(chunks_fts) AS rank
                FROM chunks_fts
                JOIN chunks c ON c.id = chunks_fts.rowid
                JOIN documents d ON d.doc_id = c.doc_id
                WHERE chunks_fts MATCH ?
                  AND (? OR d.doc_tier != 'inbox')
                  AND (? IS NULL OR d.doc_tier = ?)
        """
        if distinct_documents:
            query_sql = f"""
                WITH matches AS MATERIALIZED ({query_sql}),
                ranked AS (
                    SELECT *, ROW_NUMBER() OVER (
                        PARTITION BY doc_id ORDER BY rank, chunk_index
                    ) AS position
                    FROM matches
                )
                SELECT chunk_id, doc_id, chunk_index, title, content, doc_tier,
                       source_url, vault_path, published_at, created_at, rank
                FROM ranked WHERE position = 1
            """
        with self.connect() as conn:
            rows = conn.execute(
                query_sql + " ORDER BY rank, doc_id, chunk_index LIMIT ?",
                (match, include_inbox, doc_tier, doc_tier, limit),
            ).fetchall()
            return [dict(row) for row in rows]

    def list_unembedded_chunks(
        self,
        model: str,
        *,
        include_inbox: bool = False,
        doc_ids: list[str] | None = None,
        limit: int | None = None,
        after_chunk_id: int = 0,
    ) -> list[dict[str, Any]]:
        """List chunks missing a cached float32 embedding for the requested model."""
        clauses = ["c.id > ?", "ce.chunk_id IS NULL", "(? OR d.doc_tier != 'inbox')"]
        params: list[Any] = [model, after_chunk_id, include_inbox]
        if doc_ids is not None:
            if not doc_ids:
                return []
            clauses.append("c.doc_id IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(doc_ids))
        where = " AND ".join(clauses)
        with self.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT c.id AS chunk_id, c.doc_id, c.chunk_index, c.title, c.content
                FROM chunks c
                JOIN documents d ON d.doc_id = c.doc_id
                LEFT JOIN chunk_embeddings ce ON ce.chunk_id = c.id AND ce.model = ?
                WHERE {where}
                ORDER BY c.id
                LIMIT ?
                """,
                (*params, -1 if limit is None else limit),
            ).fetchall()
            return [dict(row) for row in rows]

    def has_chunk_embeddings(
        self, model: str, *, include_inbox: bool, doc_tier: DocumentTier | None
    ) -> bool:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT 1 FROM chunk_embeddings ce
                JOIN chunks c ON c.id = ce.chunk_id
                JOIN documents d ON d.doc_id = c.doc_id
                WHERE ce.model = ? AND (? OR d.doc_tier != 'inbox')
                    AND (? IS NULL OR d.doc_tier = ?)
                LIMIT 1
                """,
                (model, include_inbox, doc_tier, doc_tier),
            ).fetchone() is not None

    def has_searchable_chunks(
        self, *, include_inbox: bool, doc_tier: DocumentTier | None
    ) -> bool:
        with self.connect() as conn:
            return conn.execute(
                """
                SELECT 1 FROM chunks c JOIN documents d ON d.doc_id = c.doc_id
                WHERE (? OR d.doc_tier != 'inbox') AND (? IS NULL OR d.doc_tier = ?)
                LIMIT 1
                """,
                (include_inbox, doc_tier, doc_tier),
            ).fetchone() is not None

    def save_chunk_embeddings(self, model: str, vectors: Mapping[int, Sequence[float]]) -> int:
        """Insert float32 vectors only for chunks still present after embedding."""
        if not vectors:
            return 0
        now = _iso(datetime.now(UTC))
        with self.connect() as conn:
            cursor = conn.executemany(
                """
                INSERT INTO chunk_embeddings (chunk_id, model, dim, vector_blob, created_at)
                SELECT id, ?, ?, ?, ? FROM chunks WHERE id = ?
                ON CONFLICT(chunk_id, model) DO NOTHING
                """,
                (
                    (model, len(vector), _pack_chunk_vector(vector), now, chunk_id)
                    for chunk_id, vector in vectors.items()
                ),
            )
            return cursor.rowcount

    def search_vector(
        self,
        query_vector: Sequence[float],
        model: str,
        *,
        limit: int = 10,
        include_inbox: bool = False,
        doc_tier: DocumentTier | None = None,
        distinct_documents: bool = False,
    ) -> list[dict[str, Any]]:
        """Run dense cosine similarity search using sqlite-vec when available."""
        dim = len(query_vector)
        if dim == 0 or limit < 1:
            return []
        query_blob = _pack_chunk_vector(query_vector)
        with self.connect() as conn:
            if not _load_sqlite_vec(conn):
                vector_format = f"<{dim}f"
                query = struct.unpack(vector_format, query_blob)

                def distance(blob: bytes, _query_blob: bytes) -> float:
                    return _cosine_distance(query, struct.unpack(vector_format, blob))

                conn.create_function("vec_distance_cosine", 2, distance, deterministic=True)

            sql = """
                SELECT c.id AS chunk_id, c.doc_id AS doc_id, c.chunk_index, c.title, c.content,
                       d.doc_tier, d.source_url, d.vault_path, d.published_at, d.created_at,
                       COALESCE(vec_distance_cosine(ce.vector_blob, ?), 1.0) AS distance
                FROM chunk_embeddings ce
                JOIN chunks c ON c.id = ce.chunk_id
                JOIN documents d ON d.doc_id = c.doc_id
                WHERE ce.model = ? AND ce.dim = ? AND (? OR d.doc_tier != 'inbox')
                    AND (? IS NULL OR d.doc_tier = ?)
            """
            if distinct_documents:
                sql = f"""
                    WITH matches AS MATERIALIZED ({sql}),
                    ranked AS (
                        SELECT *, ROW_NUMBER() OVER (
                            PARTITION BY doc_id ORDER BY distance, chunk_index
                        ) AS position FROM matches
                    )
                    SELECT chunk_id, doc_id, chunk_index, title, content, doc_tier,
                           source_url, vault_path, published_at, created_at, distance
                    FROM ranked WHERE position = 1
                """
            rows = conn.execute(
                sql + " ORDER BY distance, doc_id, chunk_index LIMIT ?",
                (query_blob, model, dim, include_inbox, doc_tier, doc_tier, limit),
            )
            return [
                {**dict(row), "similarity": min(1.0, max(-1.0, 1.0 - row["distance"]))}
                for row in rows
            ]

    def record_feedback(
        self,
        *,
        action: str,
        channel: str,
        doc_id: str | None = None,
        raw_item_id: int | None = None,
        note: str = "",
        timeout: float = 5.0,
        event_key: str | None = None,
    ) -> int:
        """Persist a user feedback event (like/dislike/bookmark) for L1 and retrieval."""
        if action not in {"like", "dislike", "bookmark"}:
            raise ValueError(f"Unsupported feedback action: {action!r}")
        if doc_id is None and raw_item_id is None:
            raise ValueError("Feedback requires a doc_id or raw_item_id")
        now = _iso(datetime.now(UTC))
        with self.connect(timeout=timeout) as conn:
            row = conn.execute(
                """
                INSERT INTO feedback_events (
                    doc_id, raw_item_id, channel, action, note, created_at, event_key
                )
                VALUES (?, COALESCE(?, (SELECT raw_item_id FROM documents WHERE doc_id = ?)),
                        ?, ?, ?, ?, ?)
                ON CONFLICT(channel, event_key) DO NOTHING
                RETURNING id
                """,
                (doc_id, raw_item_id, doc_id, channel, action, note.strip(), now, event_key),
            ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT id FROM feedback_events WHERE channel = ? AND event_key = ?",
                    (channel, event_key),
                ).fetchone()
            return int(row["id"])

    def get_feedback_scores(self, doc_ids: Sequence[str]) -> dict[str, int]:
        """Return net (likes - dislikes) per document ID for retrieval weighting."""
        unique = list(dict.fromkeys(doc_ids))
        if not unique:
            return {}
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT doc_id,
                       SUM(CASE action WHEN 'like' THEN 1 WHEN 'dislike' THEN -1 ELSE 0 END) AS net
                FROM feedback_events
                WHERE doc_id IN (SELECT value FROM json_each(?)) AND action IN ('like', 'dislike')
                GROUP BY doc_id
                """,
                (json.dumps(unique),),
            ).fetchall()
        return {row["doc_id"]: int(row["net"] or 0) for row in rows}

    def get_document_record(self, doc_id: str) -> DocumentRecord | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
        return _document_from_row(row)

    def list_notes_since(self, since_utc_iso: str, *, limit: int = 60) -> list[DocumentRecord]:
        """Return synthesis notes created at or after the cutoff, newest first."""
        since = _iso(datetime.fromisoformat(since_utc_iso))
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM documents
                WHERE doc_tier = 'note' AND created_at >= ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT ?
                """,
                (since, max(0, limit)),
            ).fetchall()
        return [doc for row in rows if (doc := _document_from_row(row)) is not None]

    def find_note_by_url(self, normalized_url: str) -> DocumentRecord | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                WITH matching_item AS (
                    SELECT id, cluster_id, status FROM raw_items WHERE url_hash = ?
                )
                SELECT d.* FROM documents d
                WHERE d.doc_tier = 'note'
                  AND (
                    d.source_url = ?
                    OR d.raw_item_id = (SELECT id FROM matching_item)
                    OR d.cluster_id = (
                        SELECT cluster_id FROM matching_item WHERE status = 'deduped'
                    )
                  )
                ORDER BY (d.source_url = ?) DESC, d.created_at DESC
                LIMIT 1
                """,
                (compute_url_hash(normalized_url), normalized_url, normalized_url),
            ).fetchone()
        return _document_from_row(row)

    def prepare_ingest_cluster(self, raw_item_id: int, *, fetched: RawItem | None = None) -> int:
        """Reuse a representative's cluster or give a requested member its own cluster."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT r.cluster_id, c.representative_item_id
                FROM raw_items r LEFT JOIN clusters c ON c.id = r.cluster_id
                WHERE r.id = ?
                """,
                (raw_item_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Unknown raw item {raw_item_id}")
            if fetched is not None:
                authors = (
                    json.dumps(fetched.authors, ensure_ascii=False) if fetched.authors else None
                )
                conn.execute(
                    """
                    UPDATE raw_items SET summary = ?, content = ?,
                        authors_json = COALESCE(?, authors_json),
                        extra_json = json_patch(extra_json, ?)
                    WHERE id = ? AND status != 'synthesized'
                    """,
                    (
                        fetched.summary, fetched.content,
                        authors,
                        json.dumps(fetched.extra, ensure_ascii=False),
                        raw_item_id,
                    ),
                )
            cluster_id = row["cluster_id"]
            if row["representative_item_id"] == raw_item_id:
                conn.execute(
                    "UPDATE raw_items SET status = 'new' WHERE id = ? AND status != 'synthesized'",
                    (raw_item_id,),
                )
                return cluster_id
            if cluster_id is not None:
                conn.execute(
                    "UPDATE clusters SET item_count = item_count - 1 WHERE id = ?", (cluster_id,)
                )
            return self.assign_raw_cluster(conn, raw_item_id, None, datetime.now(UTC))

    def get_latest_digest(self) -> DocumentRecord | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM documents WHERE doc_tier = 'digest' "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
        return _document_from_row(row)

    def get_cluster_representative(self, cluster_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT r.* FROM clusters c
                JOIN raw_items r ON r.id = c.representative_item_id AND r.cluster_id = c.id
                WHERE c.id = ?
                """,
                (cluster_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_cluster_sources(self, cluster_id: int) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT source_id, source_type, title, url FROM raw_items "
                "WHERE cluster_id = ? ORDER BY id",
                (cluster_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def mark_synthesized(self, raw_item_id: int, cluster_id: int) -> None:
        with self.connect() as conn:
            updated = conn.execute(
                """
                UPDATE raw_items SET status = 'synthesized'
                WHERE id = ? AND cluster_id = ? AND status IN ('new', 'synthesized')
                """,
                (raw_item_id, cluster_id),
            )
            if updated.rowcount != 1:
                raise ValueError(f"Raw item {raw_item_id} is no longer eligible for synthesis")

    def get_run_usage(self, run_id: str) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                       COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                       COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                       COALESCE(SUM(json_extract(meta_json, '$.cost_known') IS NOT 1), 0)
                           AS unpriced_calls
                FROM traces WHERE run_id = ? AND span_name LIKE 'llm.%'
                """,
                (run_id,),
            ).fetchone()
        return dict(row)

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
        *,
        initial_checkpoint: tuple[str, dict[str, Any]] | None = None,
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
                    now if status != "running" else None,
                    json.dumps(stats or {}, ensure_ascii=False),
                    error,
                ),
            )
            if initial_checkpoint is not None:
                self.save_checkpoint(run_id, *initial_checkpoint, conn=conn)

    def save_checkpoint(
        self,
        run_id: str,
        step_name: str,
        state: dict[str, Any],
        *,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        """Replace a step's state, optionally in the same transaction as its writes."""
        if conn is None:
            with self.connect() as connection:
                self.save_checkpoint(run_id, step_name, state, conn=connection)
            return
        conn.execute(
            """
            INSERT INTO checkpoints (run_id, step_name, state_json, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(run_id, step_name) DO UPDATE SET
                state_json = excluded.state_json, created_at = excluded.created_at
            """,
            (run_id, step_name, json.dumps(state, ensure_ascii=False), _iso(datetime.now(UTC))),
        )

    def load_checkpoints(self, run_id: str) -> dict[str, dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT step_name, state_json FROM checkpoints WHERE run_id = ?", (run_id,)
            )
            return {row["step_name"]: json.loads(row["state_json"]) for row in rows}

    def get_pipeline_run(self, run_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM pipeline_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        return dict(row) if row else None

    def get_latest_resumable_run(self) -> dict[str, Any] | None:
        """Select an unfinished checkpointed run, including stale running rows."""
        with self.connect() as conn:
            row = conn.execute("SELECT * " + _LATEST_RESUMABLE_RUN).fetchone()
        return dict(row) if row else None

    def prune_telemetry(
        self,
        *,
        checkpoint_retention_days: int = 14,
        trace_retention_days: int = 90,
        now: datetime | None = None,
    ) -> dict[str, int]:
        """Delete expired telemetry while preserving active and resumable pipeline state."""
        if checkpoint_retention_days < 0 or trace_retention_days < 0:
            raise ValueError("Telemetry retention days must be non-negative.")
        if self._read_only:
            raise sqlite3.OperationalError("Cannot prune a read-only database")
        deleted = {"checkpoints_deleted": 0, "traces_deleted": 0}
        if checkpoint_retention_days == trace_retention_days == 0:
            return deleted

        reference = now or datetime.now(UTC)
        if reference.tzinfo is None:
            reference = reference.replace(tzinfo=UTC)
        reference = reference.astimezone(UTC)

        def cutoff_params(days: int) -> dict[str, str | None]:
            cutoff = reference - timedelta(days=days)
            # The indexed bound includes legacy timestamps with UTC offsets.
            return {
                "upper_bound": (cutoff + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "cutoff_iso": _iso(cutoff),
            }

        with self.connect() as conn:
            if checkpoint_retention_days:
                deleted["checkpoints_deleted"] = conn.execute(
                    f"""
                    DELETE FROM checkpoints
                    WHERE created_at < :upper_bound
                      AND julianday(created_at) < julianday(:cutoff_iso)
                      AND run_id NOT IN (SELECT run_id FROM pipeline_runs WHERE status = 'running')
                      AND run_id NOT IN (SELECT run_id {_LATEST_RESUMABLE_RUN})
                    """,
                    cutoff_params(checkpoint_retention_days),
                ).rowcount
            if trace_retention_days:
                deleted["traces_deleted"] = conn.execute(
                    """
                    DELETE FROM traces
                    WHERE created_at < :upper_bound
                      AND julianday(created_at) < julianday(:cutoff_iso)
                      AND (run_id IS NULL OR run_id NOT IN (
                          SELECT run_id FROM pipeline_runs WHERE status = 'running'
                      ))
                    """,
                    cutoff_params(trace_retention_days),
                ).rowcount
        return deleted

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

    def append_chat_message(self, chat_id: str, role: str, content: str) -> int:
        with self.connect() as conn:
            cursor = conn.execute(
                _INSERT_CHAT_MESSAGE, (chat_id, role, content, _iso(datetime.now(UTC)))
            )
            assert cursor.lastrowid is not None
            return cursor.lastrowid

    def append_chat_turn(
        self, chat_id: str, question: str, answer: str, *, conn: sqlite3.Connection | None = None,
    ) -> None:
        """Persist a complete turn atomically."""
        now = _iso(datetime.now(UTC))
        with (self.connect() if conn is None else nullcontext(conn)) as connection:
            connection.executemany(
                _INSERT_CHAT_MESSAGE,
                [(chat_id, "user", question, now), (chat_id, "assistant", answer, now)],
            )

    def list_recent_chat_messages(self, chat_id: str, limit: int = 12) -> list[dict[str, str]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT role, content FROM chat_messages WHERE chat_id = ? "
                "ORDER BY id DESC LIMIT ?",
                (chat_id, max(0, limit)),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def list_chat_messages_for_summary(
        self, chat_id: str, *, limit: int = 80, since_iso: str | None = None,
    ) -> list[dict[str, str]]:
        sql = "SELECT id, role, content, created_at FROM chat_messages WHERE chat_id = ?"
        params: list[str | int] = [chat_id]
        if since_iso is not None:
            sql += " AND created_at >= ?"
            params.append(since_iso)
        params.append(max(1, min(200, limit)))
        with self.connect() as conn:
            rows = conn.execute(sql + " ORDER BY created_at DESC, id DESC LIMIT ?", params)
            return [dict(row) for row in reversed(rows.fetchall())]

    def clear_chat_messages(self, chat_id: str) -> int:
        with self.connect() as conn:
            return conn.execute("DELETE FROM chat_messages WHERE chat_id = ?", (chat_id,)).rowcount

    def enqueue_pending_reply(
        self, *, channel: str, chat_id: str, message_id: str, question_text: str,
        expires_at: str, sender_open_id: str = "", sender_name: str = "",
        reply_meta: Mapping[str, Any] | None = None, kind: str = "agent",
        error_type: str = "", error_summary: str = "", next_retry_at: str | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        now = created_at or datetime.now(UTC).isoformat()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM pending_replies WHERE message_id = ?", (message_id,),
            ).fetchone()
            if existing is not None:
                return dict(existing)
            self._expire_pending_replies(conn, now)
            for scope, params, retain in (
                ("AND chat_id = ? AND sender_open_id = ?", (chat_id, sender_open_id), 2),
                ("", (), 49),
            ):
                conn.execute(
                    f"""UPDATE pending_replies SET status = 'superseded', updated_at = ?
                        WHERE id IN (
                            SELECT id FROM pending_replies WHERE status = 'pending' {scope}
                            ORDER BY id DESC LIMIT -1 OFFSET ?
                        )""",
                    (now, *params, retain),
                )
            row = conn.execute(
                """INSERT INTO pending_replies (
                       channel, chat_id, message_id, sender_open_id, sender_name, reply_meta_json,
                       kind, question_text, error_type, error_summary, next_retry_at, expires_at,
                       created_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING *""",
                (
                    channel, chat_id, message_id, sender_open_id, sender_name,
                    json.dumps(dict(reply_meta or {}), ensure_ascii=False), kind, question_text,
                    error_type, error_summary, next_retry_at or now, expires_at, now, now,
                ),
            ).fetchone()
            return dict(row)

    @staticmethod
    def _has_pending_replies_table(conn: sqlite3.Connection) -> bool:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'pending_replies'"
        ).fetchone() is not None

    def get_pending_reply(self, reply_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            if not self._has_pending_replies_table(conn):
                return None
            row = conn.execute(
                "SELECT * FROM pending_replies WHERE id = ?", (reply_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def list_pending_replies(
        self, *, status: str | None = None, channel: str | None = None, limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses = ["1 = 1"]
        params: list[str | int] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if channel is not None:
            clauses.append("channel = ?")
            params.append(channel)
        with self.connect() as conn:
            if not self._has_pending_replies_table(conn):
                return []
            rows = conn.execute(
                f"SELECT * FROM pending_replies WHERE {' AND '.join(clauses)} "
                "ORDER BY id DESC LIMIT ?", (*params, max(0, limit)),
            )
            return [dict(row) for row in rows]

    def count_pending_replies_by_status(self) -> dict[str, int]:
        counts = dict.fromkeys(PENDING_REPLY_STATUSES, 0)
        with self.connect() as conn:
            if self._has_pending_replies_table(conn):
                for status, count in conn.execute(
                    "SELECT status, COUNT(*) FROM pending_replies GROUP BY status"
                ):
                    if status in counts:
                        counts[status] = count
        return counts

    @staticmethod
    def _expire_pending_replies(conn: sqlite3.Connection, now: str) -> int:
        return conn.execute(
            """UPDATE pending_replies SET status = 'expired', updated_at = ?
               WHERE status = 'pending' AND expires_at <= ?""", (now, now),
        ).rowcount

    def expire_pending_replies(self, *, now: str) -> int:
        with self.connect() as conn:
            return self._expire_pending_replies(conn, now)

    def recover_stale_processing_replies(
        self, *, stale_before: str | None = None, now: str, channels: Sequence[str] | None = None,
    ) -> int:
        channel_filter = self._pending_reply_channel_filter(channels)
        with self.connect() as conn:
            return conn.execute(
                f"""UPDATE pending_replies SET status = 'pending', next_retry_at = ?, updated_at = ?
                    WHERE status = 'processing' AND (? IS NULL OR updated_at < ?)
                    {channel_filter}""",
                (now, now, stale_before, stale_before, *(channels or ())),
            ).rowcount

    @staticmethod
    def _pending_reply_channel_filter(channels: Sequence[str] | None) -> str:
        if channels is None:
            return ""
        if not channels:
            return " AND 0"
        return f" AND channel IN ({', '.join('?' for _ in channels)})"

    def claim_next_due_pending_reply(
        self, *, now: str, channels: Sequence[str] | None = None,
    ) -> dict[str, Any] | None:
        channel_filter = self._pending_reply_channel_filter(channels)
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._expire_pending_replies(conn, now)
            row = conn.execute(
                f"""UPDATE pending_replies SET status = 'processing', updated_at = ?
                    WHERE id = (
                        SELECT id FROM pending_replies WHERE status = 'pending'
                        AND next_retry_at <= ? {channel_filter} ORDER BY id LIMIT 1
                    ) RETURNING *""",
                (now, now, *(channels or ())),
            ).fetchone()
            return dict(row) if row is not None else None

    def mark_pending_reply_delivered(
        self, reply_id: int, *, delivered_at: str, chat_turn: tuple[str, str, str] | None = None,
    ) -> bool:
        with self.connect() as conn:
            updated = conn.execute(
                """UPDATE pending_replies
                   SET status = 'delivered', updated_at = ?, delivered_at = ?
                   WHERE id = ? AND status = 'processing'""",
                (delivered_at, delivered_at, reply_id),
            ).rowcount
            if updated and chat_turn is not None:
                self.append_chat_turn(*chat_turn, conn=conn)
            return bool(updated)

    def reschedule_pending_reply(
        self, reply_id: int, *, next_retry_at: str, error_type: str = "",
        error_summary: str = "", increment_attempt: bool = True,
        conn: sqlite3.Connection | None = None,
    ) -> bool:
        with (self.connect() if conn is None else nullcontext(conn)) as connection:
            return bool(connection.execute(
                """UPDATE pending_replies SET status = 'pending', next_retry_at = ?,
                       error_type = ?, error_summary = ?, attempt_count = attempt_count + ?,
                       updated_at = ? WHERE id = ? AND status = 'processing'""",
                (
                    next_retry_at, error_type, error_summary, int(increment_attempt),
                    datetime.now(UTC).isoformat(), reply_id,
                ),
            ).rowcount)

    def reschedule_due_pending_replies(
        self, *, now: str, next_retry_at: str, channels: Sequence[str] | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> int:
        channel_filter = self._pending_reply_channel_filter(channels)
        with (self.connect() if conn is None else nullcontext(conn)) as connection:
            return connection.execute(
                f"""UPDATE pending_replies SET next_retry_at = ?, updated_at = ?
                    WHERE status = 'pending' AND next_retry_at <= ? AND expires_at > ?
                    {channel_filter}""",
                (next_retry_at, now, now, now, *(channels or ())),
            ).rowcount

    def expedite_pending_replies(
        self, *, now: str, channels: Sequence[str] | None = None,
    ) -> int:
        if channels is not None and not channels:
            return 0
        channel_filter = self._pending_reply_channel_filter(channels)
        with self.connect() as conn:
            if not self._has_pending_replies_table(conn):
                return 0
            return conn.execute(
                f"""UPDATE pending_replies SET next_retry_at = ?, updated_at = ?
                    WHERE status = 'pending' AND next_retry_at > ? AND expires_at > ?
                    {channel_filter}""",
                (now, now, now, now, *(channels or ())),
            ).rowcount

    def mark_pending_reply_status(
        self, reply_id: int, status: str, *, error_type: str | None = None,
        error_summary: str | None = None,
    ) -> bool:
        if status not in PENDING_REPLY_STATUSES:
            raise ValueError("Unknown pending reply status")
        with self.connect() as conn:
            return bool(conn.execute(
                """UPDATE pending_replies SET status = ?, updated_at = ?,
                       error_type = COALESCE(?, error_type),
                       error_summary = COALESCE(?, error_summary)
                   WHERE id = ? AND status IN ('pending', 'processing')""",
                (status, datetime.now(UTC).isoformat(), error_type, error_summary, reply_id),
            ).rowcount)

    def supersede_pending_replies(
        self, chat_id: str, *, sender_open_id: str | None = None,
        include_processing: bool = False,
    ) -> int:
        with self.connect() as conn:
            return conn.execute(
                """UPDATE pending_replies SET status = 'superseded', updated_at = ?
                   WHERE (status = 'pending' OR (? AND status = 'processing'))
                   AND chat_id = ? AND (? IS NULL OR sender_open_id = ?)""",
                (datetime.now(UTC).isoformat(), include_processing, chat_id,
                 sender_open_id, sender_open_id),
            ).rowcount

    def cancel_pending_replies_for_user(self, chat_id: str, sender_open_id: str) -> int:
        with self.connect() as conn:
            return conn.execute(
                """UPDATE pending_replies SET status = 'cancelled', updated_at = ?
                   WHERE status = 'pending' AND chat_id = ? AND sender_open_id = ?""",
                (datetime.now(UTC).isoformat(), chat_id, sender_open_id),
            ).rowcount

    def retry_pending_reply(
        self, reply_id: int, *, now: str, expires_at: str,
        conn: sqlite3.Connection | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        return self._change_pending_reply(
            reply_id,
            """UPDATE pending_replies SET status = 'pending', next_retry_at = ?, updated_at = ?,
                   expires_at = CASE WHEN expires_at <= ? THEN ? ELSE expires_at END
               WHERE id = ? AND status IN ('pending', 'failed', 'expired') RETURNING *""",
            (now, now, now, expires_at), conn=conn,
        )

    def cancel_pending_reply(
        self, reply_id: int, *, conn: sqlite3.Connection | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        return self._change_pending_reply(
            reply_id,
            """UPDATE pending_replies SET status = 'cancelled', updated_at = ?
               WHERE id = ? AND status IN ('pending', 'failed') RETURNING *""",
            (datetime.now(UTC).isoformat(),), conn=conn,
        )

    def _change_pending_reply(
        self, reply_id: int, sql: str, params: tuple[str, ...], *, conn: sqlite3.Connection | None,
    ) -> tuple[str, dict[str, Any] | None]:
        with (self.connect() if conn is None else nullcontext(conn)) as connection:
            if conn is None:
                connection.execute("BEGIN IMMEDIATE")
            if not self._has_pending_replies_table(connection):
                return "not_found", None
            row = connection.execute(sql, (*params, reply_id)).fetchone()
            if row is not None:
                return "ok", dict(row)
            existing = connection.execute(
                "SELECT * FROM pending_replies WHERE id = ?", (reply_id,),
            ).fetchone()
            return ("conflict", dict(existing)) if existing is not None else ("not_found", None)

    def touch_qq_group_member(
        self, group_openid: str, member_openid: str, *, observed_name: str = "",
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO qq_group_members
                    (group_openid, member_openid, observed_name, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (group_openid, member_openid) DO UPDATE
                SET updated_at = excluded.updated_at,
                    observed_name = COALESCE(NULLIF(excluded.observed_name, ''),
                                             qq_group_members.observed_name)
                """,
                (group_openid, member_openid, self._clean_qq_member_name(observed_name),
                 _iso(datetime.now(UTC))),
            )

    @staticmethod
    def _clean_qq_member_name(display_name: str) -> str:
        printable = "".join(
            char for char in display_name
            if not (
                ord(char) < 32 or char == "\x7f" or unicodedata.category(char) == "Cf"
                or char == "\u034f"  # Combining grapheme joiner, also zero-width.
            )
        )
        return " ".join(printable.split()).lstrip("@ ")[:20].rstrip()

    def set_qq_group_member_name(
        self, group_openid: str, member_openid: str, display_name: str,
    ) -> str:
        name = self._clean_qq_member_name(display_name)
        key = name.lower()
        if not name or key in {"all", "everyone", "全体", "全体成员", "me", "我"}:
            raise ValueError("Choose a non-empty nickname that is not a reserved mention")
        with self.connect() as conn:
            # Keep the duplicate check and upsert atomic across concurrent writers.
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute(
                """
                SELECT 1 FROM qq_group_members
                WHERE group_openid = ? AND member_openid != ?
                  AND qq_name_key(COALESCE(NULLIF(display_name, ''), observed_name)) = ?
                """,
                (group_openid, member_openid, key),
            ).fetchone():
                raise ValueError("That nickname is already taken in this group")
            conn.execute(
                """
                INSERT INTO qq_group_members (group_openid, member_openid, display_name, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (group_openid, member_openid) DO UPDATE
                SET display_name = excluded.display_name, updated_at = excluded.updated_at
                """,
                (group_openid, member_openid, name, _iso(datetime.now(UTC))),
            )
        return name

    def list_qq_group_members(self, group_openid: str, limit: int = 50) -> list[dict[str, str]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT group_openid, member_openid, updated_at, display_name AS alias,
                       COALESCE(NULLIF(display_name, ''), observed_name) AS display_name
                FROM qq_group_members
                WHERE group_openid = ?
                ORDER BY COALESCE(NULLIF(display_name, ''), observed_name) = '',
                         qq_name_key(COALESCE(NULLIF(display_name, ''), observed_name)),
                         updated_at DESC
                LIMIT ?
                """,
                (group_openid, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_qq_group_member_name(self, group_openid: str, member_openid: str) -> str:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(NULLIF(display_name, ''), observed_name) AS display_name "
                "FROM qq_group_members "
                "WHERE group_openid = ? AND member_openid = ?",
                (group_openid, member_openid),
            ).fetchone()
        return row["display_name"] if row else ""

    def resolve_qq_group_member(self, group_openid: str, name: str) -> dict[str, str] | None:
        key = name.strip().lstrip("@").strip().lower()
        if not key:
            return None
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT member_openid, COALESCE(NULLIF(display_name, ''), observed_name) AS name,
                       display_name != '' AS has_alias
                FROM qq_group_members
                WHERE group_openid = ?
                  AND qq_name_key(COALESCE(NULLIF(display_name, ''), observed_name)) = ?
                ORDER BY has_alias DESC
                LIMIT 2
                """,
                (group_openid, key),
            ).fetchall()
        if not rows or (len(rows) > 1 and not rows[0]["has_alias"]):
            return None
        return {"member_openid": rows[0]["member_openid"], "display_name": rows[0]["name"]}

    def add_user_memory(self, scope_key: str, content: str) -> dict[str, Any]:
        content = content.strip()
        if not scope_key.strip() or not content:
            raise ValueError("Memory requires a scope and non-empty content")
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT id, scope_key, content, created_at FROM user_memories "
                "WHERE scope_key = ? AND content = ? ORDER BY id LIMIT 1",
                (scope_key, content),
            ).fetchone()
            if row is None:
                row = conn.execute(
                    "INSERT INTO user_memories (scope_key, content, created_at) VALUES (?, ?, ?) "
                    "RETURNING id, scope_key, content, created_at",
                    (scope_key, content, _iso(datetime.now(UTC))),
                ).fetchone()
            return dict(row)

    def list_user_memories(self, scope_key: str, limit: int = 20) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, scope_key, content, created_at FROM user_memories "
                "WHERE scope_key = ? ORDER BY id DESC LIMIT ?",
                (scope_key, max(0, limit)),
            )
            return [dict(row) for row in rows]

    def delete_user_memory(self, memory_id: int, *, scope_key: str) -> bool:
        with self.connect() as conn:
            return bool(conn.execute(
                "DELETE FROM user_memories WHERE id = ? AND scope_key = ?",
                (memory_id, scope_key),
            ).rowcount)

    def create_watch_job(
        self,
        *,
        chat_id: str,
        kind: str,
        title: str,
        query_or_message: str,
        schedule_kind: str,
        schedule_value: str,
        next_run_at: str,
        timezone: str = "Asia/Shanghai",
        created_by: str | None = None,
        owner_label: str | None = None,
    ) -> dict[str, Any]:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._ensure_watch_job_ownership_columns(conn)
            row = conn.execute(
                """
                INSERT INTO watch_jobs (
                    chat_id, kind, title, query_or_message, schedule_kind, schedule_value,
                    timezone, next_run_at, created_at, created_by, owner_label
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING *
                """,
                (
                    chat_id, kind, title, query_or_message, schedule_kind, schedule_value,
                    timezone, _iso(datetime.fromisoformat(next_run_at)), _iso(datetime.now(UTC)),
                    (created_by or "").strip() or None, (owner_label or "").strip() or None,
                ),
            ).fetchone()
            return dict(row)

    def list_watch_jobs(
        self, chat_id: str | None = None, *, include_disabled: bool = False
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM watch_jobs WHERE 1 = 1"
        params = ()
        if chat_id is not None:
            sql += " AND chat_id = ?"
            params = (chat_id,)
        if not include_disabled:
            sql += " AND enabled = 1"
        with self.connect() as conn:
            return [dict(row) for row in conn.execute(sql + " ORDER BY id", params)]

    def get_watch_job(
        self, job_id: int, *, conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any] | None:
        with nullcontext(conn) if conn is not None else self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM watch_jobs WHERE id = ?", (str(job_id),)
            ).fetchone()
            return dict(row) if row else None

    def update_watch_job(
        self,
        job_id: int,
        *,
        chat_id: str | None = None,
        kind: str | None = None,
        title: str | None = None,
        query_or_message: str | None = None,
        schedule_kind: str | None = None,
        schedule_value: str | None = None,
        timezone: str | None = None,
        next_run_at: str | None = None,
        enabled: bool | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> dict[str, Any] | None:
        fields = {
            "kind": kind,
            "title": title,
            "query_or_message": query_or_message,
            "schedule_kind": schedule_kind,
            "schedule_value": schedule_value,
            "timezone": timezone,
            "next_run_at": _iso(datetime.fromisoformat(next_run_at))
            if next_run_at is not None else None,
            "enabled": enabled,
        }
        updates = {name: value for name, value in fields.items() if value is not None}
        with nullcontext(conn) if conn is not None else self.connect() as connection:
            if updates:
                assignments = ", ".join(f"{name} = ?" for name in updates)
                sql = f"UPDATE watch_jobs SET {assignments} WHERE id = ?"
                params = [*updates.values(), str(job_id)]
                if chat_id is not None:
                    sql += " AND chat_id = ?"
                    params.append(chat_id)
                if not connection.execute(sql, params).rowcount:
                    return None
            job = self.get_watch_job(job_id, conn=connection)
            if job is not None and (chat_id is None or job["chat_id"] == chat_id):
                return job
            return None

    def update_watch_job_owner(
        self, job_id: int, owner_label: str | None, *, conn: sqlite3.Connection | None = None,
    ) -> bool:
        with nullcontext(conn) if conn is not None else self.connect(timeout=0.5) as connection:
            if conn is None:
                connection.execute("BEGIN IMMEDIATE")
            if not self._ensure_watch_job_ownership_columns(connection):
                return False
            return connection.execute(
                "UPDATE watch_jobs SET owner_label = ? WHERE id = ?",
                ((owner_label or "").strip() or None, job_id),
            ).rowcount > 0

    def set_watch_job_enabled(
        self,
        job_id: int,
        enabled: bool,
        *,
        chat_id: str | None = None,
        next_run_at: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> bool:
        next_run = _iso(datetime.fromisoformat(next_run_at)) if next_run_at else None
        with nullcontext(conn) if conn is not None else self.connect(timeout=0.5) as connection:
            cursor = connection.execute(
                """
                UPDATE watch_jobs SET enabled = ?, next_run_at = COALESCE(?, next_run_at)
                WHERE id = ? AND (? IS NULL OR chat_id = ?)
                """,
                (enabled, next_run, job_id, chat_id, chat_id),
            )
            return cursor.rowcount > 0

    def delete_watch_job(self, job_id: int, *, chat_id: str | None = None) -> bool:
        with self.connect(timeout=0.5) as conn:
            cursor = conn.execute(
                "DELETE FROM watch_jobs WHERE id = ? AND (? IS NULL OR chat_id = ?)",
                (job_id, chat_id, chat_id),
            )
            return cursor.rowcount > 0

    def list_due_watch_jobs(self, now_utc_iso: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM watch_jobs WHERE enabled = 1 AND next_run_at <= ?
                ORDER BY next_run_at, id
                """,
                (_iso(datetime.fromisoformat(now_utc_iso)),),
            )
            return [dict(row) for row in rows]

    def mark_watch_job_ran(
        self,
        job_id: int,
        *,
        last_run_at: str,
        next_run_at: str,
        enabled: bool = True,
        expected_next_run_at: str | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE watch_jobs SET last_run_at = ?, next_run_at = ?, enabled = ?
                WHERE id = ? AND (? IS NULL OR (enabled = 1 AND next_run_at = ?))
                """,
                (
                    _iso(datetime.fromisoformat(last_run_at)),
                    _iso(datetime.fromisoformat(next_run_at)),
                    enabled, job_id, expected_next_run_at, expected_next_run_at,
                ),
            )

    def insert_onebot_requests(
        self, requests: Sequence[NewOneBotRequest],
    ) -> list[dict[str, Any]]:
        """Return only newly inserted requests, preserving previously handled requests."""
        created_at = _iso(datetime.now(UTC))
        inserted = []
        with self.connect() as conn:
            # A dashboard can sync requests against a database created by an older bot.
            conn.execute(_ONEBOT_REQUESTS_SCHEMA)
            for request in requests:
                row = conn.execute(
                    f"""
                    INSERT INTO onebot_requests (
                        request_type, sub_type, user_id, nickname, group_id, comment, flag,
                        created_at
                    ) VALUES (
                        :request_type, :sub_type, :user_id, :nickname, :group_id, :comment, :flag,
                        :created_at
                    ) ON CONFLICT(flag) DO NOTHING RETURNING {_ONEBOT_REQUEST_FIELDS}
                    """,
                    {**request, "created_at": created_at},
                ).fetchone()
                if row is not None:
                    inserted.append(dict(row))
        return inserted

    def list_onebot_requests(
        self, *, status: OneBotRequestStatus | None = None,
    ) -> list[dict[str, Any]]:
        sql = f"SELECT {_ONEBOT_REQUEST_FIELDS} FROM onebot_requests"
        if status is not None:
            sql += " WHERE status = ?"
        with self.connect() as conn:
            try:
                rows = conn.execute(sql + " ORDER BY id DESC", () if status is None else (status,))
            except sqlite3.OperationalError as error:
                if str(error) != "no such table: onebot_requests":
                    raise
                return []
            return [dict(row) for row in rows]

    def get_onebot_request(self, request_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            try:
                row = conn.execute(
                    f"SELECT {_ONEBOT_REQUEST_FIELDS} FROM onebot_requests WHERE id = ?",
                    (str(request_id),),
                ).fetchone()
            except sqlite3.OperationalError as error:
                if str(error) != "no such table: onebot_requests":
                    raise
                return None
            return dict(row) if row is not None else None

    def claim_onebot_request(self, request_id: int, token: str) -> bool:
        """Serialize bot and dashboard decisions without holding a DB lock during a WS call."""
        now = datetime.now(UTC)
        with self.connect() as conn:
            return conn.execute(
                """UPDATE onebot_requests SET claim_token = ?, claim_until = ?
                   WHERE id = ? AND status = 'pending' AND (claim_until IS NULL OR claim_until < ?)
                """,
                (token, _iso(now + timedelta(minutes=2)), request_id, _iso(now)),
            ).rowcount == 1

    def update_onebot_request_status(
        self, request_id: int, *, claim_token: str, status: Literal["approved", "rejected"],
        remark: str, handled_by: str,
    ) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                f"""UPDATE onebot_requests
                    SET status = ?, remark = ?, handled_by = ?, handled_at = ?,
                        claim_token = NULL, claim_until = NULL
                    WHERE id = ? AND status = 'pending' AND claim_token = ?
                    RETURNING {_ONEBOT_REQUEST_FIELDS}
                """,
                (status, remark, handled_by, _iso(datetime.now(UTC)), request_id, claim_token),
            ).fetchone()
            return dict(row) if row is not None else None

    def release_onebot_request(self, request_id: int, token: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """UPDATE onebot_requests SET claim_token = NULL, claim_until = NULL
                   WHERE id = ? AND claim_token = ?""",
                (request_id, token),
            )

    def ensure_holiday_dispatch_schema(self) -> None:
        """Initialize holiday storage on Dashboard writes against an older workspace."""
        with self.connect() as conn:
            conn.executescript(_ONEBOT_HOLIDAYS_SCHEMA)

    def get_holiday_dispatch(
        self, chat_id: str, holiday_key: str, holiday_date: str,
    ) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                """SELECT * FROM onebot_holiday_dispatches
                   WHERE chat_id = ? AND holiday_key = ? AND holiday_date = ?""",
                (chat_id, holiday_key, holiday_date),
            ).fetchone()
        return dict(row) if row is not None else None

    def record_holiday_dispatch(
        self, chat_id: str, target_kind: str, target_id: str, holiday_key: str,
        holiday_name: str, holiday_date: str, status: str, *, message_preview: str = "",
        error_summary: str = "", dispatched_at: str | None = None,
    ) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute(
                """INSERT INTO onebot_holiday_dispatches (
                       chat_id, target_kind, target_id, holiday_key, holiday_name, holiday_date,
                       status, message_preview, error_summary, dispatched_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(chat_id, holiday_key, holiday_date) DO UPDATE SET
                       holiday_name = excluded.holiday_name, status = excluded.status,
                       attempt_count = onebot_holiday_dispatches.attempt_count + 1,
                       message_preview = excluded.message_preview,
                       error_summary = excluded.error_summary,
                       dispatched_at = excluded.dispatched_at
                   WHERE onebot_holiday_dispatches.status != 'sent' OR excluded.status = 'sent'
                   RETURNING *""",
                (chat_id, target_kind, target_id, holiday_key, holiday_name, holiday_date, status,
                 message_preview[:200], error_summary[:240],
                 dispatched_at or _iso(datetime.now(UTC))),
            ).fetchone()
            if row is None:
                # A later manual failure must not make a delivered greeting eligible for retry.
                row = conn.execute(
                    """UPDATE onebot_holiday_dispatches SET attempt_count = attempt_count + 1
                       WHERE chat_id = ? AND holiday_key = ? AND holiday_date = ?
                       RETURNING *""",
                    (chat_id, holiday_key, holiday_date),
                ).fetchone()
        return dict(row)

    def list_holiday_dispatches(self, limit: int = 30) -> list[dict[str, Any]]:
        with self.connect() as conn:
            try:
                rows = conn.execute(
                    "SELECT * FROM onebot_holiday_dispatches ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            except sqlite3.OperationalError as error:
                if str(error) != "no such table: onebot_holiday_dispatches":
                    raise
                return []
        return [dict(row) for row in rows]

    def claim_holiday_dispatch(
        self, chat_id: str, holiday_key: str, holiday_date: str, *, now: datetime,
    ) -> str | None:
        """Claim one scheduled delivery atomically across OneBot processes."""
        token = uuid4().hex
        key = (chat_id, holiday_key, holiday_date)
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "DELETE FROM onebot_holiday_dispatch_claims WHERE expires_at <= ?", (_iso(now),),
            )
            result = conn.execute(
                """INSERT INTO onebot_holiday_dispatch_claims
                       (chat_id, holiday_key, holiday_date, token, expires_at)
                   SELECT ?, ?, ?, ?, ? WHERE NOT EXISTS (
                       SELECT 1 FROM onebot_holiday_dispatches
                       WHERE chat_id = ? AND holiday_key = ? AND holiday_date = ?
                         AND (status != 'failed' OR attempt_count >= 3
                              OR julianday(dispatched_at) > julianday(?))
                   )
                   ON CONFLICT(chat_id, holiday_key, holiday_date) DO NOTHING""",
                (*key, token, _iso(now + timedelta(minutes=5)), *key,
                 _iso(now - timedelta(minutes=5))),
            )
        return token if result.rowcount == 1 else None

    def release_holiday_dispatch(
        self, chat_id: str, holiday_key: str, holiday_date: str, token: str,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """DELETE FROM onebot_holiday_dispatch_claims
                   WHERE chat_id = ? AND holiday_key = ? AND holiday_date = ? AND token = ?""",
                (chat_id, holiday_key, holiday_date, token),
            )

    def get_app_setting(self, key: str) -> str | None:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row is not None else None

    def list_app_setting_values_by_prefix(self, prefix: str) -> set[str]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT value FROM app_settings WHERE instr(key, ?) = 1 AND value <> ''",
                (prefix,),
            )
            return {row["value"] for row in rows}

    def set_app_setting(self, key: str, value: str) -> None:
        with self.connect() as conn:
            self._write_app_setting(conn, key, value)

    @staticmethod
    def _write_app_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            """
            INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, value, _iso(datetime.now(UTC))),
        )

    def update_app_setting(
        self, key: str, update: Callable[[str | None], str | None],
    ) -> str | None:
        """Update a setting atomically across processes. Returning None deletes it."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(_APP_SETTINGS_SCHEMA)
            row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
            value = update(row["value"] if row is not None else None)
            if value is None:
                conn.execute("DELETE FROM app_settings WHERE key = ?", (key,))
            else:
                self._write_app_setting(conn, key, value)
            return value

    def delete_app_setting(self, key: str) -> bool:
        with self.connect() as conn:
            return conn.execute("DELETE FROM app_settings WHERE key = ?", (key,)).rowcount > 0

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

"""Dashboard projections over the pipeline database."""

import json
from collections.abc import Iterable
from sqlite3 import Connection, Row
from typing import Any

from xclaw.models import DocumentTier, RawItemStatus
from xclaw.storage.db import Database


def _decode(row: Row, **fields: str) -> dict[str, Any]:
    record = dict(row)
    for column, name in fields.items():
        record[name] = json.loads(record.pop(column))
    return record


def _counts(conn: Connection, sql: str, keys: Iterable[str]) -> dict[str, int]:
    counts = dict(conn.execute(sql).fetchall())
    return {key: counts.get(key, 0) for key in keys}


def _table_exists(conn: Connection, table_name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table_name,)
        ).fetchone()
        is not None
    )


def _stage7_counts(conn: Connection) -> dict[str, int]:
    counts = {}
    for table, projections in (
        (
            "watch_jobs",
            {
                "watch_jobs_active": "COUNT(*) FILTER (WHERE enabled = 1)",
                "watch_jobs_total": "COUNT(*)",
            },
        ),
        (
            "chat_messages",
            {"chat_sessions_count": "COUNT(DISTINCT chat_id)", "chat_messages_count": "COUNT(*)"},
        ),
        ("custom_sources", {"custom_sources_count": "COUNT(*)"}),
        ("user_memories", {"user_memories_count": "COUNT(*)"}),
        (
            "raw_items",
            {"manual_ingests_count": "COUNT(*) FILTER (WHERE source_id = 'manual-ingest')"},
        ),
    ):
        if _table_exists(conn, table):
            values = conn.execute(
                f"SELECT {', '.join(projections.values())} FROM {table}"
            ).fetchone()
            counts.update(zip(projections, values, strict=True))
        else:
            counts.update(dict.fromkeys(projections, 0))
    return counts


def overview(db: Database, model: str) -> dict[str, Any]:
    with db.connect() as conn:
        conn.execute("BEGIN")
        sources = conn.execute("""
            SELECT s.id, s.name, s.type, COALESCE(s.enabled_override, s.enabled) AS enabled,
                   s.last_fetched_at, COUNT(r.id) AS item_count
            FROM sources s LEFT JOIN raw_items r ON r.source_id = s.id
            GROUP BY s.id ORDER BY s.id
        """).fetchall()
        raw = _counts(conn, "SELECT status, COUNT(*) FROM raw_items GROUP BY status", RawItemStatus)
        tiers = _counts(
            conn, "SELECT doc_tier, COUNT(*) FROM documents GROUP BY doc_tier", DocumentTier
        )
        feedback = _counts(
            conn,
            "SELECT action, COUNT(*) FROM feedback_events GROUP BY action",
            ("like", "dislike", "bookmark"),
        )
        clusters = conn.execute("SELECT COUNT(*) FROM clusters").fetchone()[0]
        coverage = dict(
            conn.execute(
                """
            SELECT COUNT(*) AS chunks_count,
                   COUNT(*) FILTER (WHERE d.doc_tier != 'inbox') AS searchable_chunks,
                   COUNT(ce.chunk_id) FILTER (WHERE d.doc_tier != 'inbox') AS embedded_chunks
            FROM chunks c JOIN documents d ON d.doc_id = c.doc_id
            LEFT JOIN chunk_embeddings ce ON ce.chunk_id = c.id AND ce.model = ?
        """,
                (model,),
            ).fetchone()
        )
        usage = dict(
            conn.execute("""
            SELECT COUNT(*) AS traces_count,
                   COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS tokens,
                   COALESCE(SUM(cost_usd), 0.0) AS cost_usd,
                   COUNT(*) FILTER (WHERE span_name LIKE 'llm.%'
                       AND json_extract(meta_json, '$.cost_known') IS NOT 1) AS unpriced_calls
            FROM traces
        """).fetchone()
        )
        stage7 = _stage7_counts(conn)
    searchable = coverage["searchable_chunks"]
    return {
        "sources_count": len(sources),
        "by_source": [dict(row) for row in sources],
        "raw_items": raw,
        "clusters_count": clusters,
        "documents": tiers,
        **coverage,
        **usage,
        "vector_coverage": coverage["embedded_chunks"] / searchable if searchable else 0.0,
        "feedback": feedback,
        **stage7,
    }


def watch_jobs(db: Database, limit: int = 100) -> list[dict[str, Any]]:
    with db.connect() as conn:
        conn.execute("BEGIN")
        if not _table_exists(conn, "watch_jobs"):
            return []
        # Feishu commands can derive the title directly from the private payload.
        return [
            dict(row)
            for row in conn.execute(
                """
            SELECT id, kind,
                   CASE WHEN instr(query_or_message, title) = 1
                          OR (query_or_message != '' AND instr(title, query_or_message) > 0)
                          OR (chat_id != '' AND instr(title, chat_id) > 0)
                        THEN '[redacted]' ELSE title END AS title,
                   schedule_kind, schedule_value, timezone, enabled, next_run_at, last_run_at,
                   created_at,
                   CASE WHEN length(chat_id) > 6 THEN '...' || substr(chat_id, -6)
                        ELSE '***' END AS chat_id_masked
            FROM watch_jobs ORDER BY enabled DESC, next_run_at ASC, id DESC LIMIT ?
            """,
                (limit,),
            )
        ]


def recent_runs(db: Database, limit: int) -> list[dict[str, Any]]:
    with db.connect() as conn:
        return [
            _decode(row, stats_json="stats")
            for row in conn.execute(
                "SELECT * FROM pipeline_runs ORDER BY started_at DESC, rowid DESC LIMIT ?", (limit,)
            )
        ]


def run_detail(db: Database, run_id: str) -> dict[str, Any] | None:
    with db.connect() as conn:
        conn.execute("BEGIN")
        run = conn.execute("SELECT * FROM pipeline_runs WHERE run_id = ?", (run_id,)).fetchone()
        if run is None:
            return None
        checkpoints = conn.execute(
            "SELECT * FROM checkpoints WHERE run_id = ? ORDER BY created_at, id", (run_id,)
        )
        spans = conn.execute(
            "SELECT * FROM traces WHERE run_id = ? ORDER BY created_at, id", (run_id,)
        )
        return {
            "run": _decode(run, stats_json="stats"),
            "checkpoints": [_decode(row, state_json="state") for row in checkpoints],
            "traces": [_decode(row, meta_json="metadata") for row in spans],
        }


def traces(
    db: Database,
    *,
    run_id: str | None,
    span_name: str | None,
    model: str | None,
    status: str | None,
    limit: int,
) -> list[dict[str, Any]]:
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM traces
            WHERE (? IS NULL OR run_id = ?) AND (? IS NULL OR span_name = ?)
              AND (? IS NULL OR model = ?) AND (? IS NULL OR status = ?)
            ORDER BY created_at DESC, id DESC LIMIT ?
        """,
            (run_id, run_id, span_name, span_name, model, model, status, status, limit),
        )
        return [_decode(row, meta_json="metadata") for row in rows]


def documents(
    db: Database,
    *,
    doc_tier: DocumentTier | None,
    include_inbox: bool,
    limit: int,
    offset: int,
) -> list[dict[str, Any]]:
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT doc_id, doc_tier, raw_item_id, cluster_id, title, source_type, source_url,
                   summary, tags_json, vault_path, published_at, created_at
            FROM documents WHERE (? OR doc_tier != 'inbox') AND (? IS NULL OR doc_tier = ?)
            ORDER BY COALESCE(published_at, created_at) DESC, doc_id LIMIT ? OFFSET ?
        """,
            (include_inbox, doc_tier, doc_tier, limit, offset),
        )
        return [_decode(row, tags_json="tags") for row in rows]

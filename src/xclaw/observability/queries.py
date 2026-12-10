"""Dashboard projections over the pipeline database."""

import json
from collections.abc import Iterable
from datetime import datetime, timedelta
from sqlite3 import Connection, Row
from typing import Any

from xclaw.config import Settings
from xclaw.models import DocumentTier, RawItemStatus
from xclaw.observability.runtime import (
    CHANNEL_LABELS,
    CHANNELS,
    classify_channel,
    classify_chat_type,
    mask_chat_id,
    parse_timestamp,
    read_bot_runtimes,
    sanitize_error,
    utc_now,
)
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
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(sources)")}
        enabled = (
            "COALESCE(s.enabled_override, s.enabled)"
            if "enabled_override" in columns
            else "s.enabled"
        )
        sources = conn.execute(f"""
            SELECT s.id, s.name, s.type, {enabled} AS enabled,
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
        if _table_exists(conn, "chunk_embeddings"):
            coverage_row = conn.execute(
                """
                SELECT COUNT(*) AS chunks_count,
                       COUNT(*) FILTER (WHERE d.doc_tier != 'inbox') AS searchable_chunks,
                       COUNT(ce.chunk_id) FILTER (WHERE d.doc_tier != 'inbox') AS embedded_chunks
                FROM chunks c JOIN documents d ON d.doc_id = c.doc_id
                LEFT JOIN chunk_embeddings ce ON ce.chunk_id = c.id AND ce.model = ?
                """,
                (model,),
            ).fetchone()
        else:
            coverage_row = conn.execute("""
                SELECT COUNT(*) AS chunks_count,
                       COUNT(*) FILTER (WHERE d.doc_tier != 'inbox') AS searchable_chunks,
                       0 AS embedded_chunks
                FROM chunks c JOIN documents d ON d.doc_id = c.doc_id
            """).fetchone()
        coverage = dict(coverage_row)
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


_TRACE_CHANNEL = (
    "CASE "
    + " ".join(
        "WHEN " + " OR ".join(f"run_id GLOB '{kind}-{channel}-*'" for kind in (
            "chat", "edit", "vision",
        )) + f" THEN '{channel}'"
        for channel in CHANNELS
    )
    + " END"
)
_CHAT_CHANNEL = """
    CASE WHEN chat_id GLOB 'qq:*' THEN 'qq'
         WHEN chat_id GLOB 'onebot:*' THEN 'onebot' ELSE 'feishu' END
"""


def _windows(now: datetime) -> dict[str, str]:
    return {
        "now": now.isoformat(),
        "day_ago": (now - timedelta(days=1)).isoformat(),
        "week_ago": (now - timedelta(days=7)).isoformat(),
        "first_date": (now.date() - timedelta(days=6)).isoformat(),
    }


def _ratio(numerator: int, denominator: int) -> float:
    return numerator / denominator if denominator else 0.0


def _trace_rollups(
    conn: Connection, windows: dict[str, str], *, by_channel: bool = False,
) -> dict[str | None, dict[str, Any]]:
    """Aggregate trace metrics and compute nearest-rank latency percentiles."""
    attribution = _TRACE_CHANNEL if by_channel else "NULL"
    rows = conn.execute(f"""
        WITH base AS (
            SELECT {attribution} AS channel,
                   julianday(created_at) BETWEEN julianday(:day_ago) AND julianday(:now) AS recent,
                   status != 'ok' AS failed, prompt_tokens + completion_tokens AS tokens,
                   cost_usd, latency_ms
            FROM traces
        ), ranked AS (
            SELECT channel, latency_ms, recent, failed,
                   ROW_NUMBER() OVER (PARTITION BY channel ORDER BY latency_ms) AS total_rank,
                   COUNT(*) OVER (PARTITION BY channel) AS total_count,
                   ROW_NUMBER() OVER (
                       PARTITION BY channel, recent, failed ORDER BY latency_ms
                   ) AS rank,
                   COUNT(*) OVER (PARTITION BY channel, recent, failed) AS n
            FROM base WHERE latency_ms IS NOT NULL AND (:include_total_p95 OR recent)
        ), percentiles AS (
            SELECT channel,
                   MAX(latency_ms) FILTER (
                       WHERE recent AND NOT failed AND rank = (95 * n + 99) / 100
                   ) AS p95_latency_ms_24h,
                   MAX(latency_ms) FILTER (WHERE total_rank = (95 * total_count + 99) / 100)
                       AS p95_latency_ms_total
            FROM ranked GROUP BY channel
        ), rollups AS (
            SELECT channel, COUNT(*) AS calls_total,
                   COUNT(*) FILTER (WHERE recent) AS calls_24h,
                   COUNT(*) FILTER (WHERE failed) AS errors_total,
                   COUNT(*) FILTER (WHERE recent AND failed) AS errors_24h,
                   COALESCE(SUM(tokens), 0) AS tokens_total,
                   COALESCE(SUM(tokens) FILTER (WHERE recent), 0) AS tokens_24h,
                   COALESCE(SUM(cost_usd), 0.0) AS cost_usd_total,
                   COALESCE(SUM(cost_usd) FILTER (WHERE recent), 0.0) AS cost_usd_24h,
                   AVG(latency_ms) FILTER (WHERE recent) AS avg_latency_ms_24h
            FROM base GROUP BY channel
        )
        SELECT rollups.*, percentiles.p95_latency_ms_24h, percentiles.p95_latency_ms_total
        FROM rollups LEFT JOIN percentiles ON rollups.channel IS percentiles.channel
    """, {**windows, "include_total_p95": not by_channel})
    rollups = {}
    for row in rows:
        metrics = dict(row)
        channel = metrics.pop("channel")
        metrics["error_rate_24h"] = _ratio(metrics["errors_24h"], metrics["calls_24h"])
        rollups[channel] = metrics
    return rollups


def _empty_trace_summary() -> dict[str, Any]:
    return dict(
        calls_24h=0, errors_24h=0, error_rate_24h=0.0, tokens_24h=0, cost_usd_24h=0.0,
        avg_latency_ms_24h=None, p95_latency_ms_24h=None, calls_total=0, errors_total=0,
        tokens_total=0, cost_usd_total=0.0, p95_latency_ms_total=None,
        interactive_calls_24h=0, interactive_p95_latency_ms_24h=None,
        pipeline_calls_24h=0, pipeline_p95_latency_ms_24h=None,
    )


def _activity_buckets(now: datetime) -> tuple[dict[str, dict], dict[str, dict]]:
    hour = now.replace(minute=0, second=0, microsecond=0)
    hourly = {
        (hour - timedelta(hours=ago)).strftime("%Y-%m-%dT%H:00:00Z"): dict.fromkeys(CHANNELS, 0)
        for ago in range(23, -1, -1)
    }
    daily = {
        (now.date() - timedelta(days=ago)).isoformat(): dict.fromkeys(CHANNELS, 0)
        for ago in range(6, -1, -1)
    }
    return hourly, daily


def _chat_activity(
    conn: Connection, bots: dict[str, dict[str, Any]], now: datetime,
    windows: dict[str, str],
) -> dict[str, Any]:
    hourly, daily = _activity_buckets(now)
    recent = []
    if _table_exists(conn, "chat_messages"):
        sessions = conn.execute("""
            SELECT chat_id, COUNT(*) AS message_count,
                   COUNT(*) FILTER (WHERE role = 'user') AS user_messages,
                   COUNT(*) FILTER (WHERE role = 'assistant') AS assistant_messages,
                   COUNT(*) FILTER (WHERE julianday(created_at)
                       BETWEEN julianday(:day_ago) AND julianday(:now)) AS last_24h,
                   COUNT(*) FILTER (WHERE julianday(created_at)
                       BETWEEN julianday(:week_ago) AND julianday(:now)) AS last_7d,
                   strftime('%Y-%m-%dT%H:%M:%fZ', MAX(julianday(created_at))) AS last_message_at
            FROM chat_messages GROUP BY chat_id ORDER BY last_message_at DESC, chat_id
        """, windows)
        for row in sessions:
            chat_id = row["chat_id"]
            channel, chat_type = classify_channel(chat_id), classify_chat_type(chat_id)
            bot = bots[channel]
            counts, messages = bot["sessions"], bot["messages"]
            counts["total"] += 1
            counts["active_24h"] += row["last_24h"] > 0
            counts["active_7d"] += row["last_7d"] > 0
            counts["group_count"] += chat_type == "group"
            counts["private_count"] += chat_type == "private"
            messages["total"] += row["message_count"]
            messages["user_total"] += row["user_messages"]
            messages["assistant_total"] += row["assistant_messages"]
            messages["last_24h"] += row["last_24h"]
            messages["last_7d"] += row["last_7d"]
            if messages["last_message_at"] is None:
                messages["last_message_at"] = row["last_message_at"]
            if len(recent) < 30:
                recent.append(dict(
                    chat_id_masked=mask_chat_id(chat_id), channel=channel, chat_type=chat_type,
                    message_count=row["message_count"], user_messages=row["user_messages"],
                    assistant_messages=row["assistant_messages"],
                    last_message_at=row["last_message_at"],
                ))
        for hour, channel, count in conn.execute(f"""
            SELECT strftime('%Y-%m-%dT%H:00:00Z', created_at) AS hour,
                   {_CHAT_CHANNEL} AS channel, COUNT(*)
            FROM chat_messages
            WHERE julianday(created_at) BETWEEN julianday(:first_date) AND julianday(:now)
            GROUP BY hour, channel
        """, windows):
            if hour in hourly:
                hourly[hour][channel] = count
            if hour and hour[:10] in daily:
                daily[hour[:10]][channel] += count

    return {
        "recent_sessions": recent,
        "hourly_24h": [dict(hour=key, **counts, total=sum(counts.values()))
                       for key, counts in hourly.items()],
        "daily_7d": [dict(date=key, **counts, total=sum(counts.values()))
                     for key, counts in daily.items()],
    }


def bot_analytics(
    db: Database, settings: Settings, *, now: datetime | None = None, stale_seconds: int = 120,
) -> dict[str, Any]:
    current = utc_now(now)
    windows = _windows(current)
    runtimes = read_bot_runtimes(
        settings.data_dir, settings, stale_seconds=stale_seconds, now=current,
    )
    bots = {
        channel: {
            "channel": channel, "display_name": CHANNEL_LABELS[channel],
            "configured": runtimes[channel]["configured"], "runtime": runtimes[channel],
            "sessions": dict(total=0, active_24h=0, active_7d=0, group_count=0, private_count=0),
            "messages": dict(
                total=0, user_total=0, assistant_total=0, last_24h=0, last_7d=0,
                reply_ratio=0.0, last_message_at=None,
            ),
            "watch_jobs_active": 0, "feedback_count": 0, "group_members_count": 0,
        }
        for channel in CHANNELS
    }
    with db.connect() as conn:
        conn.execute("BEGIN")
        activity = _chat_activity(conn, bots, current, windows)
        rollups = {}
        if _table_exists(conn, "traces"):
            rollups = _trace_rollups(conn, windows, by_channel=True)
        if _table_exists(conn, "watch_jobs"):
            for channel, count in conn.execute(f"""
                SELECT {_CHAT_CHANNEL} AS channel, COUNT(*) FROM watch_jobs
                WHERE enabled = 1 GROUP BY channel
            """):
                bots[channel]["watch_jobs_active"] = count
        if _table_exists(conn, "feedback_events"):
            for channel, count in conn.execute("""
                SELECT channel, COUNT(*) FROM feedback_events GROUP BY channel
            """):
                if channel in bots:
                    bots[channel]["feedback_count"] = count
        if _table_exists(conn, "qq_group_members"):
            counts = conn.execute("""
                SELECT COUNT(*) FILTER (WHERE group_openid GLOB 'onebot:*') AS onebot,
                       COUNT(*) FILTER (WHERE NOT (group_openid GLOB 'onebot:*')) AS qq
                FROM qq_group_members
            """).fetchone()
            for channel in ("onebot", "qq"):
                bots[channel]["group_members_count"] = counts[channel]

    for channel, bot in bots.items():
        messages = bot["messages"]
        messages["reply_ratio"] = _ratio(messages["assistant_total"], messages["user_total"])
        metrics = rollups.get(channel, _empty_trace_summary())
        bot["traces"] = {
            "total_calls": metrics["calls_total"],
            **{key: metrics[key] for key in (
                "calls_24h", "errors_24h", "error_rate_24h", "tokens_total", "tokens_24h",
                "cost_usd_total", "avg_latency_ms_24h", "p95_latency_ms_24h",
            )},
        }

    def totals(block: str, keys: tuple[str, ...]) -> dict[str, Any]:
        return {key: sum(bot[block][key] for bot in bots.values()) for key in keys}

    messages = totals("messages", ("total", "user_total", "assistant_total", "last_24h", "last_7d"))
    messages["reply_ratio"] = _ratio(messages["assistant_total"], messages["user_total"])
    messages["last_message_at"] = max(
        (bot["messages"]["last_message_at"] for bot in bots.values()
         if bot["messages"]["last_message_at"]), default=None,
    )
    traces_total = totals("traces", (
        "total_calls", "calls_24h", "errors_24h", "tokens_total", "tokens_24h", "cost_usd_total",
    ))
    traces_total["error_rate_24h"] = _ratio(traces_total["errors_24h"], traces_total["calls_24h"])
    summary = {
        "sessions": totals("sessions", ("total", "active_24h", "active_7d", "group_count",
                                       "private_count")),
        "messages": messages,
        "traces": traces_total,
        "unattributed_traces_24h": rollups.get(None, {}).get("calls_24h", 0),
        **{key: sum(bot[key] for bot in bots.values()) for key in (
            "watch_jobs_active", "feedback_count", "group_members_count",
        )},
    }
    return {"bots": list(bots.values()), "summary": summary, **activity}


def _llm_latency_breakdown(conn: Connection, windows: dict[str, str]) -> dict[str, Any]:
    row = conn.execute("""
        WITH samples AS (
            SELECT latency_ms, CASE
                WHEN run_id GLOB 'chat-*' OR run_id GLOB 'edit-*' OR run_id GLOB 'vision-*'
                     OR span_name = 'llm.stream' THEN 'interactive'
                WHEN span_name != 'llm.embed' THEN 'pipeline'
            END AS category
            FROM traces
            WHERE status = 'ok' AND latency_ms IS NOT NULL
                AND julianday(created_at) BETWEEN julianday(:day_ago) AND julianday(:now)
        ), ranked AS (
            SELECT category, latency_ms,
                   ROW_NUMBER() OVER (PARTITION BY category ORDER BY latency_ms) AS rank,
                   COUNT(*) OVER (PARTITION BY category) AS n
            FROM samples WHERE category IS NOT NULL
        )
        SELECT COUNT(*) FILTER (WHERE category = 'interactive') AS interactive_calls_24h,
               MAX(latency_ms) FILTER (
                   WHERE category = 'interactive' AND rank = (95 * n + 99) / 100
               ) AS interactive_p95_latency_ms_24h,
               COUNT(*) FILTER (WHERE category = 'pipeline') AS pipeline_calls_24h,
               MAX(latency_ms) FILTER (
                   WHERE category = 'pipeline' AND rank = (95 * n + 99) / 100
               ) AS pipeline_p95_latency_ms_24h
        FROM ranked
    """, windows).fetchone()
    return dict(row)


def _model_analytics(conn: Connection, windows: dict[str, str]) -> list[dict[str, Any]]:
    rows = conn.execute("""
        WITH ranked AS (
            SELECT model, span_name, status, prompt_tokens, completion_tokens, cost_usd, latency_ms,
                   ROW_NUMBER() OVER (PARTITION BY model, span_name ORDER BY latency_ms) AS rank,
                   COUNT(*) OVER (PARTITION BY model, span_name) AS n,
                   julianday(created_at) BETWEEN julianday(:day_ago) AND julianday(:now) AS recent
            FROM traces
        )
        SELECT model, span_name, COUNT(*) AS calls, COUNT(*) FILTER (WHERE recent) AS calls_24h,
               COUNT(*) FILTER (WHERE status != 'ok') AS errors,
               COUNT(*) FILTER (WHERE status != 'ok' AND recent) AS errors_24h,
               SUM(prompt_tokens) AS prompt_tokens, SUM(completion_tokens) AS completion_tokens,
               SUM(prompt_tokens + completion_tokens) AS total_tokens, SUM(cost_usd) AS cost_usd,
               AVG(latency_ms) AS avg_latency_ms, MAX(latency_ms) AS max_latency_ms,
               MAX(latency_ms) FILTER (WHERE rank = (95 * n + 99) / 100) AS p95_latency_ms
        FROM ranked GROUP BY model, span_name ORDER BY calls DESC, model, span_name
    """, windows)
    return [dict(row, error_rate=_ratio(row["errors"], row["calls"])) for row in rows]


def _json_object(value: str) -> dict[str, Any]:
    try:
        obj = json.loads(value)
    except (ValueError, TypeError, RecursionError):
        return {}
    return obj if isinstance(obj, dict) else {}


def _error_summary(meta_json: str) -> str | None:
    metadata = _json_object(meta_json)
    for key in ("error_summary", "error_message", "error", "error_type", "message"):
        value = metadata.get(key)
        if isinstance(value, dict):
            value = value.get("message") or value.get("type")
        if isinstance(value, str) and (summary := sanitize_error(value)):
            return summary
    return None


def llm_analytics(db: Database, *, now: datetime | None = None) -> dict[str, Any]:
    current = utc_now(now)
    windows = _windows(current)
    summary = _empty_trace_summary()
    dates = (current.date() - timedelta(days=ago) for ago in range(6, -1, -1))
    daily = {
        day: dict(date=day, calls=0, errors=0, tokens=0, cost_usd=0.0, avg_latency_ms=None)
        for day in (date.isoformat() for date in dates)
    }
    models = []
    errors = []
    with db.connect() as conn:
        conn.execute("BEGIN")
        if _table_exists(conn, "traces"):
            summary = _trace_rollups(conn, windows).get(None, summary)
            summary.update(_llm_latency_breakdown(conn, windows))
            models = _model_analytics(conn, windows)
            for row in conn.execute("""
                SELECT date(created_at) AS date, COUNT(*) AS calls,
                       COUNT(*) FILTER (WHERE status != 'ok') AS errors,
                       SUM(prompt_tokens + completion_tokens) AS tokens,
                       SUM(cost_usd) AS cost_usd, AVG(latency_ms) AS avg_latency_ms
                FROM traces
                WHERE julianday(created_at) BETWEEN julianday(:first_date) AND julianday(:now)
                GROUP BY date
            """, windows):
                if row["date"] in daily:
                    daily[row["date"]] = dict(row)
            for row in conn.execute(f"""
                SELECT id, created_at, run_id, {_TRACE_CHANNEL} AS channel,
                       span_name, model, status, latency_ms, meta_json
                FROM traces WHERE status != 'ok'
                ORDER BY julianday(created_at) DESC, id DESC LIMIT 30
            """):
                record = dict(row)
                record["error_summary"] = _error_summary(record.pop("meta_json"))
                errors.append(record)
    return {"summary": summary, "by_model": models, "daily_7d": list(daily.values()),
            "recent_errors": errors}


def _source_errors(conn: Connection) -> list[dict[str, Any]]:
    run = conn.execute("""
        SELECT run_id, stats_json FROM pipeline_runs
        WHERE pipeline_type IN ('heartbeat', 'digest', 'collect')
        ORDER BY julianday(started_at) DESC, rowid DESC LIMIT 1
    """).fetchone()
    if run is None:
        return []
    stats = _json_object(run["stats_json"])
    sources = next(
        (stats[key] for key in ("source_errors", "errors", "sources")
         if isinstance(stats.get(key), list)),
        None,
    )
    if sources is None and _table_exists(conn, "checkpoints"):
        checkpoint = conn.execute("""
            SELECT state_json FROM checkpoints WHERE run_id = ? AND step_name = 'collect'
            ORDER BY id DESC LIMIT 1
        """, (run["run_id"],)).fetchone()
        if checkpoint:
            sources = _json_object(checkpoint["state_json"]).get("sources")
    if not isinstance(sources, list):
        return []
    return [
        {
            "source_id": source.get("source_id"),
            "name": source.get("name") or source.get("source_name"),
            "error": sanitize_error(str(source["error"])) if source.get("error") else None,
            "repo_errors_count": len(source["repo_errors"])
            if isinstance(source.get("repo_errors"), dict) else 0,
        }
        for source in sources
        if isinstance(source, dict) and (source.get("error") or source.get("repo_errors"))
    ]


def pipeline_health(
    db: Database, settings: Settings, *, now: datetime | None = None,
) -> dict[str, Any]:
    current = utc_now(now)
    latest = None
    stuck = []
    sources = []
    source_errors = []
    failed = overdue = searchable = embedded = 0
    with db.connect() as conn:
        conn.execute("BEGIN")
        if _table_exists(conn, "pipeline_runs"):
            latest_row = conn.execute("""
                SELECT run_id, pipeline_type, started_at, finished_at FROM pipeline_runs
                WHERE pipeline_type IN ('heartbeat', 'digest')
                  AND status IN ('completed', 'complete')
                ORDER BY julianday(COALESCE(finished_at, started_at)) DESC, rowid DESC LIMIT 1
            """).fetchone()
            if latest_row is not None:
                latest = dict(latest_row)
                completed = parse_timestamp(latest["finished_at"] or latest["started_at"])
                latest["age_minutes"] = (
                    max(0.0, (current - completed).total_seconds() / 60) if completed else None
                )
            stuck = [
                dict(row) for row in conn.execute("""
                    SELECT run_id, pipeline_type, started_at FROM pipeline_runs
                    WHERE status = 'running' AND julianday(started_at) < julianday(?)
                    ORDER BY julianday(started_at), run_id
                """, ((current - timedelta(minutes=30)).isoformat(),))
            ]
            source_errors = _source_errors(conn)
        if _table_exists(conn, "sources"):
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(sources)")}
            enabled = (
                "COALESCE(enabled_override, enabled)"
                if "enabled_override" in columns else "enabled"
            )
            for row in conn.execute(f"""
                SELECT id, name, last_fetched_at FROM sources WHERE {enabled} = 1 ORDER BY id
            """):
                fetched_at = parse_timestamp(row["last_fetched_at"])
                stale = fetched_at is None or current - fetched_at > timedelta(days=1)
                sources.append(dict(row, stale=stale))
        if _table_exists(conn, "raw_items"):
            failed = conn.execute(
                "SELECT COUNT(*) FROM raw_items WHERE status = 'failed'"
            ).fetchone()[0]
        if _table_exists(conn, "watch_jobs"):
            overdue = conn.execute("""
                SELECT COUNT(*) FROM watch_jobs
                WHERE enabled = 1 AND julianday(next_run_at) < julianday(?)
            """, ((current - timedelta(minutes=15)).isoformat(),)).fetchone()[0]
        if _table_exists(conn, "chunks") and _table_exists(conn, "documents"):
            searchable = conn.execute("""
                SELECT COUNT(*) FROM chunks c JOIN documents d ON d.doc_id = c.doc_id
                WHERE d.doc_tier != 'inbox'
            """).fetchone()[0]
            if searchable and _table_exists(conn, "chunk_embeddings"):
                embedded = conn.execute("""
                    SELECT COUNT(*) FROM chunks c JOIN documents d ON d.doc_id = c.doc_id
                    WHERE d.doc_tier != 'inbox' AND EXISTS (
                        SELECT 1 FROM chunk_embeddings ce WHERE ce.chunk_id = c.id AND ce.model = ?
                    )
                """, (settings.embed_model,)).fetchone()[0]
    return {
        "latest_completed_run": latest, "stuck_runs": stuck, "enabled_sources": sources,
        "failed_raw_items": failed, "overdue_watch_jobs": overdue, "searchable_chunks": searchable,
        "embedded_chunks": embedded, "vector_coverage": _ratio(embedded, searchable),
        "recent_source_errors": source_errors,
    }

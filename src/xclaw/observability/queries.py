"""Dashboard projections over the pipeline database."""

import json
import re
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from sqlite3 import Connection, Row
from typing import Any

from xclaw.channels.recovery import question_preview
from xclaw.config import Settings
from xclaw.models import DocumentTier, RawItemStatus
from xclaw.observability.controls import resolve_effective_bot_controls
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
from xclaw.pipeline.watchlist import format_local_time, parse_monthly_schedule
from xclaw.storage.db import Database

LATENCY_BASELINE_KEY = "dashboard_latency_baseline_at"


def pending_reply_item(record: dict[str, Any]) -> dict[str, Any]:
    fields = (
        "id", "channel", "chat_id", "message_id", "sender_open_id", "sender_name", "kind",
        "question_text", "error_type", "error_summary", "status", "attempt_count",
        "next_retry_at", "expires_at", "created_at", "updated_at", "delivered_at",
    )
    return {
        **{field: record[field] for field in fields},
        "channel_label": CHANNEL_LABELS.get(record["channel"], record["channel"]),
        "question_preview": question_preview(record["question_text"]),
    }


def pending_replies(
    db: Database, *, status: str | None = None, channel: str | None = None, limit: int = 100,
) -> dict[str, Any]:
    return {
        "counts": db.count_pending_replies_by_status(),
        "items": [
            pending_reply_item(record)
            for record in db.list_pending_replies(status=status, channel=channel, limit=limit)
        ],
    }

_STUCK_AFTER = timedelta(minutes=30)
_OVERDUE_AFTER = timedelta(minutes=15)
_CHAT_CHANNEL = """
    CASE WHEN chat_id GLOB 'qq:*' THEN 'qq'
         WHEN chat_id GLOB 'onebot:*' THEN 'onebot' ELSE 'feishu' END
"""
# Chat commands can derive the title directly from the private payload.
_WATCH_JOB_FIELDS = """
    id, kind, chat_id,
    CASE WHEN instr(query_or_message, title) = 1
           OR (query_or_message != '' AND instr(title, query_or_message) > 0)
           OR (chat_id != '' AND instr(title, chat_id) > 0)
         THEN '[redacted]' ELSE title END AS title,
    schedule_kind, schedule_value, timezone, enabled, next_run_at, last_run_at, created_at
"""
_WEEKDAY_LABELS = dict(zip(
    ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"), "一二三四五六日", strict=True,
))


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


def _columns(conn: Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute("SELECT name FROM pragma_table_info(?)", (table,))}


def _optional(columns: set[str], name: str) -> str:
    return name if name in columns else f"NULL AS {name}"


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


def _mask_id(value: str | None) -> str | None:
    if not value:
        return None
    return "..." + value[-6:] if len(value) > 6 else "***"


def _format_schedule_summary(schedule_kind: str, schedule_value: str) -> str:
    if schedule_kind == "once":
        return f"单次 {schedule_value}"
    if schedule_kind == "daily":
        return f"每天 {schedule_value}"
    if schedule_kind == "weekly":
        parts = schedule_value.upper().split()
        if len(parts) == 2 and parts[0] in _WEEKDAY_LABELS:
            return f"每周{_WEEKDAY_LABELS[parts[0]]} {parts[1]}"
    if schedule_kind == "monthly":
        try:
            day, clock = parse_monthly_schedule(schedule_value)
        except ValueError:
            return schedule_value
        return f"每月月末 {clock}" if day == "LAST" else f"每月 {day} 日 {clock}"
    return schedule_value


def _job_ownership(
    chat_id: str, created_by: str | None, owner_label: str | None,
) -> dict[str, Any]:
    channel, chat_type = classify_channel(chat_id), classify_chat_type(chat_id)
    channel_label = CHANNEL_LABELS[channel]
    chat_type_label = {"group": "群聊", "private": "私聊", "feishu": "飞书会话"}[chat_type]
    chat_id_masked = _mask_id(chat_id)
    owner_label = (owner_label or "").strip() or None
    if owner_label:
        owner = owner_label
    else:
        session = "会话" if chat_type == "feishu" else chat_type_label
        owner = f"{session} ({chat_id_masked})"
    return {
        "channel": channel,
        "channel_label": channel_label,
        "chat_type": chat_type,
        "chat_type_label": chat_type_label,
        "chat_id_masked": chat_id_masked,
        "created_by_masked": _mask_id(created_by),
        "owner_label": owner_label,
        "owner_display": f"{channel_label} · {owner}",
    }


def _job_id_masker(chat_id: str, created_by: str | None) -> Callable[[str], str]:
    identifiers = sorted({value for value in (chat_id, created_by) if value}, key=len, reverse=True)
    if not identifiers:
        return lambda text: text
    pattern = re.compile("|".join(map(re.escape, identifiers)))
    # Match both IDs in one pass so one replacement can't modify the other.
    return lambda text: pattern.sub(lambda match: _mask_id(match[0]) or "", text)


def _mask_trace_value(value: Any, mask: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return mask(value)
    if isinstance(value, list):
        return [_mask_trace_value(item, mask) for item in value]
    if isinstance(value, dict):
        return {mask(key): _mask_trace_value(item, mask) for key, item in value.items()}
    return value


def _watch_job_fields(columns: set[str]) -> str:
    return ", ".join((
        _WATCH_JOB_FIELDS, _optional(columns, "created_by"), _optional(columns, "owner_label"),
    ))


def _job_projection(
    row: Row, now: datetime,
) -> tuple[dict[str, Any], dict[str, Any], Callable[[str], str]]:
    job = dict(row)
    chat_id, created_by, owner_label = (job.pop(key) for key in (
        "chat_id", "created_by", "owner_label",
    ))
    mask = _job_id_masker(chat_id, created_by)
    ownership = _job_ownership(chat_id, created_by, mask(owner_label) if owner_label else None)
    next_run = parse_timestamp(job["next_run_at"])
    if not job["enabled"]:
        status = "paused"
    elif next_run is not None and next_run < now - _OVERDUE_AFTER:
        status = "overdue"
    else:
        status = "active"
    try:
        next_run_local = format_local_time(job["next_run_at"], job["timezone"])
    except (ValueError, OverflowError):
        next_run_local = job["next_run_at"]
    schedule_summary = _format_schedule_summary(job["schedule_kind"], job["schedule_value"])
    if job["title"] != "[redacted]":
        job["title"] = mask(job["title"])
    for key in ("schedule_value", "timezone", "next_run_at", "last_run_at", "created_at"):
        if job[key] is not None:
            job[key] = mask(job[key])
    if "title_full" in job:
        job.update(
            title_full=mask(row["title_full"]),
            title_redacted=row["title"] != row["title_full"],
            query_or_message=mask(row["query_or_message"]),
            overdue=status == "overdue",
        )
    return {
        **job,
        **ownership,
        "kind_label": "定时提醒" if job["kind"] == "reminder" else "情报监控",
        "schedule_summary": mask(schedule_summary),
        "next_run_local": mask(next_run_local),
        "status": status,
    }, ownership, mask


def watch_jobs(
    db: Database,
    *,
    limit: int = 100,
    channel: str | None = None,
    kind: str | None = None,
    enabled: bool | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    current = utc_now(now)
    with db.connect() as conn:
        conn.execute("BEGIN")
        columns = _columns(conn, "watch_jobs")
        if not columns:
            return []
        rows = conn.execute(f"""
            SELECT {_watch_job_fields(columns)} FROM watch_jobs
            WHERE (? IS NULL OR ({_CHAT_CHANNEL}) = ?)
              AND (? IS NULL OR kind = ?) AND (? IS NULL OR enabled = ?)
            ORDER BY enabled DESC, next_run_at ASC, id DESC LIMIT ?
        """, (channel, channel, kind, kind, enabled, enabled, limit))
        return [_job_projection(row, current)[0] for row in rows]


def watch_job_detail(
    db: Database, job_id: int, *, now: datetime | None = None,
) -> dict[str, Any] | None:
    current = utc_now(now)
    with db.connect() as conn:
        conn.execute("BEGIN")
        columns = _columns(conn, "watch_jobs")
        if not columns:
            return None
        row = conn.execute(f"""
            SELECT {_watch_job_fields(columns)}, title AS title_full, query_or_message
            FROM watch_jobs WHERE id = ?
        """, (str(job_id),)).fetchone()
        if row is None:
            return None

        job, ownership, mask = _job_projection(row, current)
        chat = (row["chat_id"],)
        message_count, last_message_at = 0, None
        if _table_exists(conn, "chat_messages"):
            message_count, last_message_at = conn.execute(
                "SELECT COUNT(*), MAX(created_at) FROM chat_messages WHERE chat_id = ?", chat,
            ).fetchone()
        sibling_jobs_count = conn.execute(
            "SELECT COUNT(*) FROM watch_jobs WHERE chat_id = ?", chat,
        ).fetchone()[0]
        recent_traces = []
        if _table_exists(conn, "traces"):
            traces = conn.execute("""
                SELECT * FROM traces WHERE run_id GLOB ?
                ORDER BY created_at DESC, id DESC LIMIT 15
            """, (f"watch-{job_id}-*",))
            recent_traces = [
                {
                    key: _mask_trace_value(value, mask)
                    for key, value in _decode(trace, meta_json="metadata").items()
                }
                for trace in traces
            ]
        return {
            "job": job,
            "ownership": {
                **ownership,
                "session_message_count": message_count,
                "session_last_message_at": mask(last_message_at) if last_message_at else None,
                "sibling_jobs_count": sibling_jobs_count,
            },
            "recent_traces": recent_traces,
        }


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


def _windows(now: datetime) -> dict[str, str]:
    return {
        "now": now.isoformat(),
        "day_ago": (now - timedelta(days=1)).isoformat(),
        "week_ago": (now - timedelta(days=7)).isoformat(),
        "first_date": (now.date() - timedelta(days=6)).isoformat(),
    }


def _latency_window(
    conn: Connection, now: datetime, windows: dict[str, str],
) -> tuple[str, str | None]:
    if _table_exists(conn, "app_settings") and {"key", "value"} <= _columns(conn, "app_settings"):
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = ?", (LATENCY_BASELINE_KEY,),
        ).fetchone()
        if row is not None:
            baseline_at = parse_timestamp(row["value"])
            if baseline_at is not None and now - timedelta(days=1) < baseline_at <= now:
                baseline = baseline_at.isoformat()
                return baseline, baseline
    return windows["day_ago"], None


def _ratio(numerator: int, denominator: int) -> float:
    return numerator / denominator if denominator else 0.0


def _trace_source(conn: Connection) -> str | None:
    """Keep available trace evidence on workspaces predating optional metrics."""
    columns = _columns(conn, "traces")
    if not {"created_at", "status"} <= columns:
        return None
    defaults = {
        "id": "rowid", "run_id": "NULL", "span_name": "NULL", "model": "NULL",
        "meta_json": "NULL", "latency_ms": "NULL", "prompt_tokens": "0",
        "completion_tokens": "0", "cost_usd": "0.0",
    }
    extra = [f"{value} AS {name}" for name, value in defaults.items() if name not in columns]
    return f"(SELECT *, {', '.join(extra)} FROM traces)" if extra else "traces"


def _trace_rollups(
    conn: Connection, windows: dict[str, str], source: str, *, by_channel: bool = False,
) -> dict[str | None, dict[str, Any]]:
    """Aggregate trace metrics and compute nearest-rank latency percentiles."""
    attribution = _TRACE_CHANNEL if by_channel else "NULL"
    rows = conn.execute(f"""
        WITH base AS (
            SELECT {attribution} AS channel,
                   julianday(created_at) BETWEEN julianday(:day_ago) AND julianday(:now) AS recent,
                   status != 'ok' AS failed, prompt_tokens + completion_tokens AS tokens,
                   cost_usd, latency_ms
            FROM {source}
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
        interactive_p50_latency_ms_24h=None, interactive_second_max_latency_ms_24h=None,
        pipeline_calls_24h=0, pipeline_p95_latency_ms_24h=None,
        batch_calls_24h=0, batch_p95_latency_ms_24h=None,
        latency_baseline_at=None,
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
    if {"chat_id", "role", "created_at"} <= _columns(conn, "chat_messages"):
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


def _directory_member_rows(conn: Connection) -> list[dict[str, Any]]:
    columns = _columns(conn, "qq_group_members")
    if not columns:
        return []
    name = (
        "COALESCE(NULLIF(display_name, ''), observed_name)"
        if "observed_name" in columns else "display_name"
    )
    rows = conn.execute(f"""
        SELECT group_openid, member_openid, {name} AS display_name, updated_at
        FROM qq_group_members
        ORDER BY updated_at DESC, group_openid, member_openid
    """).fetchall()
    members = []
    for row in rows:
        group = row["group_openid"]
        if group.startswith("onebot:"):
            channel = "onebot"
            group = group.removeprefix("onebot:").removeprefix("group:")
        else:
            channel = "qq"
            group = group.removeprefix("qq:group:")
        members.append({
            "channel": channel, "group_id": group, "user_id": row["member_openid"],
            "display_name": row["display_name"], "last_active_at": row["updated_at"],
        })
    return members


def _known_directory(db: Database, effective: dict[str, Any]) -> dict[str, Any]:
    with db.connect() as conn:
        members = _directory_member_rows(conn)
        sessions = conn.execute("""
            SELECT chat_id, MAX(created_at) AS last_active_at FROM chat_messages
            GROUP BY chat_id
        """).fetchall() if _table_exists(conn, "chat_messages") else []

    groups: dict[tuple[str, str], dict[str, Any]] = {}
    users: dict[tuple[str, str], dict[str, Any]] = {}

    def group(channel: str, group_id: str) -> dict[str, Any]:
        return groups.setdefault((channel, group_id), {
            "channel": channel, "group_id": group_id, "members": set(),
            "rule_count": 0, "allowlisted": False, "last_active_at": None,
        })

    def user(channel: str, user_id: str) -> dict[str, Any]:
        return users.setdefault((channel, user_id), {
            "channel": channel, "user_id": user_id, "display_name": "", "groups": set(),
            "has_private_session": False, "allowlisted": False,
            "group_rule_count": 0, "has_private_rule": False, "last_active_at": None,
        })

    def touch(entry: dict[str, Any], timestamp: str) -> None:
        if timestamp > (entry["last_active_at"] or ""):
            entry["last_active_at"] = timestamp

    for member in members:
        channel, group_id, user_id = (member[key] for key in ("channel", "group_id", "user_id"))
        g, u = group(channel, group_id), user(channel, user_id)
        g["members"].add(user_id)
        u["groups"].add(group_id)
        if not u["display_name"]:
            u["display_name"] = member["display_name"]
        touch(g, member["last_active_at"])
        touch(u, member["last_active_at"])

    for row in sessions:
        chat_id, timestamp = row["chat_id"], row["last_active_at"]
        channel = classify_channel(chat_id)
        if channel == "feishu":
            touch(group(channel, chat_id), timestamp)
        elif chat_id.startswith(f"{channel}:group:"):
            touch(group(channel, chat_id.split(":", 2)[2]), timestamp)
        elif chat_id.startswith(("onebot:private:", "qq:private:", "qq:c2c:")):
            u = user(channel, chat_id.split(":", 2)[2])
            u["has_private_session"] = True
            touch(u, timestamp)

    for group_id in effective["onebot_allowed_groups"]:
        group("onebot", group_id)["allowlisted"] = True
    for user_id in effective["onebot_allowed_users"]:
        user("onebot", user_id)["allowlisted"] = True
    for rule in effective["group_user_rules"]:
        channel, group_id, user_id = (rule[key] for key in ("channel", "group_id", "user_id"))
        group(channel, group_id)["rule_count"] += 1
        u = user(channel, user_id)
        u["groups"].add(group_id)
        u["group_rule_count"] += 1
        if not u["display_name"]:
            u["display_name"] = rule["label"]
    for rule in effective["private_user_rules"]:
        u = user(rule["channel"], rule["user_id"])
        u["has_private_rule"] = True
        if not u["display_name"]:
            u["display_name"] = rule["label"]

    for g in groups.values():
        g["member_count"] = len(g.pop("members"))
    for u in users.values():
        u["groups"] = sorted(u["groups"])

    # Stable sorting keeps IDs ascending within otherwise equal priority and activity.
    group_list = sorted(groups.values(), key=lambda g: (g["group_id"], g["channel"]))
    group_list.sort(key=lambda g: (
        g["rule_count"], g["member_count"], g["last_active_at"] or "",
    ), reverse=True)
    user_list = sorted(users.values(), key=lambda u: (u["user_id"], u["channel"]))
    user_list.sort(key=lambda u: (
        u["has_private_rule"], u["group_rule_count"], u["has_private_session"],
        u["last_active_at"] or "",
    ), reverse=True)
    return {
        "known_group_members": [
            {key: value for key, value in member.items() if key != "last_active_at"}
            for member in members[:300]
        ],
        "known_groups": group_list[:200],
        "known_private_users": user_list[:300],
    }


def bot_controls_payload(db: Database, settings: Settings) -> dict[str, Any]:
    resolved = resolve_effective_bot_controls(db, settings)
    runtimes = read_bot_runtimes(settings.data_dir, settings)
    effective = resolved["effective"]
    resolved["channels"] = [
        {
            "channel": channel, "display_name": CHANNEL_LABELS[channel],
            "configured": runtime["configured"], "status": runtime["effective_status"],
            "paused": channel in effective["paused_channels"],
            "mode": effective["onebot_mode"] if channel == "onebot" else runtime["mode"],
            "shared_process": runtime["shared_process"],
        }
        for channel, runtime in runtimes.items()
    ]
    resolved.update(_known_directory(db, effective))
    return resolved


def bot_analytics(
    db: Database, settings: Settings, *, now: datetime | None = None, stale_seconds: int = 120,
) -> dict[str, Any]:
    current = utc_now(now)
    windows = _windows(current)
    runtimes = read_bot_runtimes(
        settings.data_dir, settings, stale_seconds=stale_seconds, now=current,
    )
    resolved = resolve_effective_bot_controls(db, settings)
    effective = resolved["effective"]
    for channel, runtime in runtimes.items():
        runtime["paused"] = channel in effective["paused_channels"]
    if resolved["controls"]["onebot_mode_override"] is not None:
        runtimes["onebot"]["mode"] = effective["onebot_mode"]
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
        if source := _trace_source(conn):
            rollups = _trace_rollups(conn, windows, source, by_channel=True)
        if {"enabled", "chat_id"} <= _columns(conn, "watch_jobs"):
            for channel, count in conn.execute(f"""
                SELECT {_CHAT_CHANNEL} AS channel, COUNT(*) FROM watch_jobs
                WHERE enabled = 1 GROUP BY channel
            """):
                bots[channel]["watch_jobs_active"] = count
        if "channel" in _columns(conn, "feedback_events"):
            for channel, count in conn.execute("""
                SELECT channel, COUNT(*) FROM feedback_events GROUP BY channel
            """):
                if channel in bots:
                    bots[channel]["feedback_count"] = count
        if "group_openid" in _columns(conn, "qq_group_members"):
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


def _latency_category(conn: Connection, source: str) -> str:
    weekly = f"{source}.run_id GLOB 'weekly-*'"
    if {"run_id", "pipeline_type"} <= _columns(conn, "pipeline_runs"):
        weekly += f""" OR EXISTS (
            SELECT 1 FROM pipeline_runs pr
            WHERE pr.run_id = {source}.run_id AND pr.pipeline_type = 'weekly'
        )"""
    return f"""
        CASE WHEN {source}.run_id GLOB 'chat-*' OR {source}.run_id GLOB 'edit-*'
                  OR {source}.run_id GLOB 'vision-*' OR {source}.span_name = 'llm.stream'
             THEN 'interactive'
             WHEN ({weekly}) AND {source}.span_name != 'llm.embed' THEN 'batch'
             WHEN {source}.span_name != 'llm.embed' THEN 'pipeline' END
    """


_RECENT = "julianday(created_at) BETWEEN julianday(:day_ago) AND julianday(:now)"
_LATENCY_SAMPLE = """status = 'ok' AND latency_ms IS NOT NULL
    AND julianday(created_at) BETWEEN julianday(:latency_since) AND julianday(:now)"""


def _llm_latency_breakdown(
    conn: Connection, windows: dict[str, str], source: str, *, latency_since: str | None = None,
) -> dict[str, Any]:
    category = _latency_category(conn, "trace")
    row = conn.execute(f"""
        WITH samples AS (
            SELECT latency_ms, {category} AS category
            FROM {source} AS trace WHERE {_LATENCY_SAMPLE}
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
               MAX(latency_ms) FILTER (
                   WHERE category = 'interactive' AND rank = (50 * n + 99) / 100
               ) AS interactive_p50_latency_ms_24h,
               MAX(latency_ms) FILTER (
                   WHERE category = 'interactive' AND n >= 2 AND rank = n - 1
               ) AS interactive_second_max_latency_ms_24h,
               COUNT(*) FILTER (WHERE category = 'pipeline') AS pipeline_calls_24h,
               MAX(latency_ms) FILTER (
                   WHERE category = 'pipeline' AND rank = (95 * n + 99) / 100
               ) AS pipeline_p95_latency_ms_24h,
               COUNT(*) FILTER (WHERE category = 'batch') AS batch_calls_24h,
               MAX(latency_ms) FILTER (
                   WHERE category = 'batch' AND rank = (95 * n + 99) / 100
               ) AS batch_p95_latency_ms_24h
        FROM ranked
    """, {**windows, "latency_since": latency_since or windows["day_ago"]}).fetchone()
    return dict(row)


def _model_analytics(
    conn: Connection, windows: dict[str, str], source: str,
) -> list[dict[str, Any]]:
    rows = conn.execute(f"""
        WITH ranked AS (
            SELECT model, span_name, status, prompt_tokens, completion_tokens, cost_usd, latency_ms,
                   ROW_NUMBER() OVER (PARTITION BY model, span_name ORDER BY latency_ms) AS rank,
                   COUNT(*) OVER (PARTITION BY model, span_name) AS n,
                   julianday(created_at) BETWEEN julianday(:day_ago) AND julianday(:now) AS recent
            FROM {source}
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


def _trace_evidence(row: Row) -> dict[str, Any]:
    record = dict(row)
    record["error_summary"] = _error_summary(record.pop("meta_json"))
    return record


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
        latency_since, baseline_at = _latency_window(conn, current, windows)
        if source := _trace_source(conn):
            summary = _trace_rollups(conn, windows, source).get(None, summary)
            summary.update(
                _llm_latency_breakdown(conn, windows, source, latency_since=latency_since),
            )
            models = _model_analytics(conn, windows, source)
            for row in conn.execute(f"""
                SELECT date(created_at) AS date, COUNT(*) AS calls,
                       COUNT(*) FILTER (WHERE status != 'ok') AS errors,
                       SUM(prompt_tokens + completion_tokens) AS tokens,
                       SUM(cost_usd) AS cost_usd, AVG(latency_ms) AS avg_latency_ms
                FROM {source}
                WHERE julianday(created_at) BETWEEN julianday(:first_date) AND julianday(:now)
                GROUP BY date
            """, windows):
                if row["date"] in daily:
                    daily[row["date"]] = dict(row)
            for row in conn.execute(f"""
                SELECT id, created_at, run_id, {_TRACE_CHANNEL} AS channel,
                       span_name, model, status, latency_ms, meta_json
                FROM {source} WHERE status != 'ok'
                ORDER BY julianday(created_at) DESC, id DESC LIMIT 30
            """):
                errors.append(_trace_evidence(row))
        summary["latency_baseline_at"] = baseline_at
    return {"summary": summary, "by_model": models, "daily_7d": list(daily.values()),
            "recent_errors": errors}


def _source_errors(conn: Connection, columns: set[str]) -> list[dict[str, Any]]:
    run = conn.execute(f"""
        SELECT run_id, {_optional(columns, "stats_json")} FROM pipeline_runs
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
    if sources is None and {"run_id", "step_name", "state_json"} <= _columns(conn, "checkpoints"):
        checkpoint = conn.execute("""
            SELECT state_json FROM checkpoints WHERE run_id = ? AND step_name = 'collect'
            ORDER BY rowid DESC LIMIT 1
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
        runs = _columns(conn, "pipeline_runs")
        if {"run_id", "pipeline_type", "started_at", "status"} <= runs:
            finished = "finished_at" if "finished_at" in runs else "NULL"
            latest_row = conn.execute(f"""
                SELECT run_id, pipeline_type, started_at, {finished} AS finished_at
                FROM pipeline_runs
                WHERE pipeline_type IN ('heartbeat', 'digest')
                  AND status IN ('completed', 'complete')
                ORDER BY julianday(COALESCE({finished}, started_at)) DESC, rowid DESC LIMIT 1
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
                """, ((current - _STUCK_AFTER).isoformat(),))
            ]
            source_errors = _source_errors(conn, runs)
        columns = _columns(conn, "sources")
        if {"id", "name", "enabled"} <= columns:
            enabled = (
                "COALESCE(enabled_override, enabled)"
                if "enabled_override" in columns else "enabled"
            )
            for row in conn.execute(f"""
                SELECT id, name, {_optional(columns, "last_fetched_at")}
                FROM sources WHERE {enabled} = 1 ORDER BY id
            """):
                fetched_at = parse_timestamp(row["last_fetched_at"])
                stale = fetched_at is None or current - fetched_at > timedelta(days=1)
                sources.append(dict(row, stale=stale))
        if "status" in _columns(conn, "raw_items"):
            failed = conn.execute(
                "SELECT COUNT(*) FROM raw_items WHERE status = 'failed'"
            ).fetchone()[0]
        if {"enabled", "next_run_at"} <= _columns(conn, "watch_jobs"):
            overdue = conn.execute("""
                SELECT COUNT(*) FROM watch_jobs
                WHERE enabled = 1 AND julianday(next_run_at) < julianday(?)
            """, ((current - _OVERDUE_AFTER).isoformat(),)).fetchone()[0]
        chunks = _columns(conn, "chunks")
        if "doc_id" in chunks and {"doc_id", "doc_tier"} <= _columns(conn, "documents"):
            searchable = conn.execute("""
                SELECT COUNT(*) FROM chunks c JOIN documents d ON d.doc_id = c.doc_id
                WHERE d.doc_tier != 'inbox'
            """).fetchone()[0]
            if searchable and _has_embeddings(conn, chunks):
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


def diagnostic_traces(
    db: Database, now: datetime, *, channel: str | None = None, latency: str | None = None,
    latency_since: str | None = None,
) -> list[dict[str, Any]]:
    """Select evidence using the supplied diagnostic snapshot's window when available."""
    now = utc_now(now)
    windows = _windows(now)
    with db.connect() as conn:
        conn.execute("BEGIN")
        source = _trace_source(conn)
        if not source:
            return []
        where = f"status != 'ok' AND {_RECENT}"
        order = "julianday(created_at) DESC, id DESC"
        if channel is not None:
            where = f"status != 'ok' AND ({_TRACE_CHANNEL}) = :channel"
        elif latency is not None:
            if latency_since is None:
                latency_since, _ = _latency_window(conn, now, windows)
            category = _latency_category(conn, "trace")
            where = f"{_LATENCY_SAMPLE} AND ({category}) = :latency"
            order = "latency_ms DESC, " + order
        rows = conn.execute(f"""
            SELECT created_at, run_id, span_name, model, status, latency_ms, meta_json
            FROM {source} AS trace WHERE {where} ORDER BY {order} LIMIT 15
        """, {**windows, "channel": channel, "latency": latency, "latency_since": latency_since})
        return [_trace_evidence(row) for row in rows]


def diagnostic_runs(
    db: Database, now: datetime, *, stuck_first: bool,
) -> tuple[list[dict[str, Any]], str | None]:
    with db.connect() as conn:
        conn.execute("BEGIN")
        columns = _columns(conn, "pipeline_runs")
        if not {"run_id", "pipeline_type", "status", "started_at"} <= columns:
            return [], None
        checkpoints = _columns(conn, "checkpoints")
        last_step = "NULL"
        resumable = None
        if {"step_name", "run_id"} <= checkpoints:
            order = "created_at DESC, rowid DESC" if "created_at" in checkpoints else "rowid DESC"
            last_step = f"""(SELECT step_name FROM checkpoints
                              WHERE run_id = r.run_id ORDER BY {order} LIMIT 1)"""
            # The latest resumable run can be outside the ten displayed rows.
            resumable = conn.execute("""
                SELECT run_id FROM pipeline_runs r
                WHERE pipeline_type IN ('heartbeat', 'digest')
                  AND status IN ('failed', 'interrupted')
                  AND EXISTS (SELECT 1 FROM checkpoints
                              WHERE run_id = r.run_id AND step_name = 'collect')
                ORDER BY julianday(started_at) DESC, rowid DESC LIMIT 1
            """).fetchone()
        rows = conn.execute(f"""
            SELECT run_id, pipeline_type, status, started_at, {_optional(columns, "finished_at")},
                   {last_step} AS last_checkpoint, {_optional(columns, "error")}
            FROM pipeline_runs r WHERE pipeline_type IN ('heartbeat', 'digest')
            ORDER BY (? AND status = 'running' AND julianday(started_at) < julianday(?)) DESC,
                     julianday(started_at) DESC, rowid DESC LIMIT 10
        """, (stuck_first, (now - _STUCK_AFTER).isoformat()))
        return (
            [dict(row, error=sanitize_error(row["error"])) for row in rows],
            resumable["run_id"] if resumable else None,
        )


def diagnostic_failed_items(db: Database) -> list[dict[str, Any]]:
    with db.connect() as conn:
        columns = _columns(conn, "raw_items")
        if not {"id", "status"} <= columns:
            return []
        fields = ", ".join(_optional(columns, name) for name in (
            "source_id", "title", "l1_reason", "fetched_at",
        ))
        rows = conn.execute(f"""
            SELECT id, {fields} FROM raw_items WHERE status = 'failed'
            ORDER BY fetched_at DESC, id DESC LIMIT 30
        """)
        return [dict(row, l1_reason=sanitize_error(row["l1_reason"])) for row in rows]


def diagnostic_jobs(db: Database, now: datetime) -> list[dict[str, Any]]:
    with db.connect() as conn:
        columns = _columns(conn, "watch_jobs")
        if not {"id", "enabled", "next_run_at"} <= columns:
            return []
        fields = ", ".join(_optional(columns, name) for name in (
            "title", "chat_id", "query_or_message", "schedule_kind", "schedule_value",
            "last_run_at",
        ))
        rows = conn.execute(f"""
            SELECT id, next_run_at, {fields}, julianday(next_run_at) < julianday(?) AS overdue
            FROM watch_jobs WHERE enabled = 1 ORDER BY overdue DESC, julianday(next_run_at), id
        """, ((now - _OVERDUE_AFTER).isoformat(),))
        jobs = []
        for row in rows:
            chat_id, title, body = row["chat_id"], row["title"], row["query_or_message"]
            # Like /jobs, suppress titles derived from private reminder content.
            if not title or body is None or body.startswith(title) or (body and body in title):
                title = "[redacted]"
            elif chat_id:
                title = title.replace(chat_id, mask_chat_id(chat_id))
            jobs.append(dict(
                id=row["id"], name=title, channel=classify_channel(chat_id) if chat_id else None,
                schedule=" ".join(filter(None, (row["schedule_kind"], row["schedule_value"]))),
                next_run_at=row["next_run_at"], last_run_at=row["last_run_at"],
                status="逾期" if row["overdue"] else "正常",
            ))
        return jobs


def _has_embeddings(conn: Connection, chunks: set[str]) -> bool:
    return "id" in chunks and {"chunk_id", "model"} <= _columns(conn, "chunk_embeddings")


def diagnostic_missing_vectors(db: Database, model: str) -> list[dict[str, Any]]:
    with db.connect() as conn:
        chunks, docs = _columns(conn, "chunks"), _columns(conn, "documents")
        if "doc_id" not in chunks or not {"doc_id", "doc_tier"} <= docs:
            return []
        missing = ""
        if _has_embeddings(conn, chunks):
            missing = """AND NOT EXISTS (
                SELECT 1 FROM chunk_embeddings ce WHERE ce.chunk_id = c.id AND ce.model = :model
            )"""
        title = "d.title" if "title" in docs else "NULL"
        created = "d.created_at" if "created_at" in docs else "NULL"
        rows = conn.execute(f"""
            SELECT d.doc_id, {title} AS title, d.doc_tier, COUNT(*) AS missing_chunks,
                   {created} AS created_at
            FROM chunks c JOIN documents d ON d.doc_id = c.doc_id
            WHERE d.doc_tier != 'inbox' {missing}
            GROUP BY d.doc_id ORDER BY missing_chunks DESC, created_at DESC, d.doc_id LIMIT 20
        """, {"model": model})
        return [dict(row) for row in rows]

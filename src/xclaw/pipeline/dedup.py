"""L0 greedy clustering of new raw intelligence items."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from math import fsum, hypot
from sqlite3 import Connection
from typing import Any

from xclaw.llm.embeddings import EMBEDDING_BATCH_SIZE, EmbeddingProvider, validate_embeddings
from xclaw.models import RawItemStatus, SourceType
from xclaw.storage.db import Database

_SOURCE_PRIORITY = {SourceType.ARXIV: 3, SourceType.GITHUB_RELEASES: 2, SourceType.RSS: 1}


@dataclass
class DedupResult:
    semantic_dedup: bool
    cluster_ids: list[int] = field(default_factory=list)
    created: int = 0
    merged: int = 0


def _unit(vector: Sequence[float]) -> tuple[float, ...]:
    scale = max(abs(value) for value in vector)
    scaled = [value / scale for value in vector]
    norm = hypot(*scaled)
    return tuple(value / norm for value in scaled)


def _match(
    vector: tuple[float, ...],
    candidates: Mapping[int, tuple[float, ...]],
    threshold: float,
) -> int | None:
    closest = None
    best = threshold
    for cluster_id, candidate in candidates.items():
        if len(vector) == len(candidate):
            score = min(
                1.0, fsum(left * right for left, right in zip(vector, candidate, strict=True))
            )
            if score >= best and (closest is None or score > best):
                closest, best = cluster_id, score
    return closest


def _priority(item: dict[str, Any]) -> tuple[int, int, int]:
    return _SOURCE_PRIORITY[item["source_type"]], len(item["content"]), -item["id"]


async def run_dedup(
    db: Database,
    provider: EmbeddingProvider | None,
    *,
    model: str,
    run_id: str,
    raw_item_ids: list[int] | None = None,
    threshold: float = 0.86,
    window_days: int = 7,
    now: datetime | None = None,
    on_complete: Callable[[DedupResult, Connection], None] | None = None,
) -> DedupResult:
    if not 0 < threshold <= 1 or window_days < 1:
        raise ValueError("Dedup requires a similarity in (0, 1] and a positive window")
    now = now or datetime.now(UTC)
    items = (
        db.list_unscored_raw_items()
        if raw_item_ids is None
        else db.list_raw_items(item_ids=raw_item_ids)
    )
    pending = [
        item for item in items if item["status"] == RawItemStatus.NEW and item["cluster_id"] is None
    ]
    pending.sort(key=_priority, reverse=True)
    result = DedupResult(semantic_dedup=provider is not None)
    vectors: dict[int, Sequence[float]] = {}
    if provider is not None:
        vectors.update(db.get_raw_embeddings([item["id"] for item in pending], model))
        missing = [item for item in pending if item["id"] not in vectors]
        for start in range(0, len(missing), EMBEDDING_BATCH_SIZE):
            batch = missing[start : start + EMBEDDING_BATCH_SIZE]
            embedded = await provider.embed(
                [f"{item['title']}\n\n{item['summary']}".strip() or item["url"] for item in batch],
                run_id=run_id,
            )
            validate_embeddings(embedded, len(batch))
            saved = dict(zip((item["id"] for item in batch), embedded, strict=True))
            db.save_raw_embeddings(model, saved)
            vectors.update(saved)

    cluster_ids = set()
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        previous = (
            {
                cluster_id: _unit(vector)
                for cluster_id, vector in db.recent_cluster_embeddings(
                    conn, model, now - timedelta(days=window_days)
                )
            }
            if provider is not None and pending
            else {}
        )
        current: dict[int, tuple[float, ...]] = {}
        for item in [*pending, *(item for item in items if item["cluster_id"] is not None)]:
            row = conn.execute(
                "SELECT status, cluster_id FROM raw_items WHERE id = ?", (item["id"],)
            ).fetchone()
            if row is None:
                continue
            if row["cluster_id"] is not None:
                cluster_ids.add(row["cluster_id"])
                continue
            if row["status"] != RawItemStatus.NEW:
                continue
            vector = _unit(vectors[item["id"]]) if provider is not None else ()
            matched = _match(vector, previous, threshold)
            replace = None
            if matched is not None:
                incumbent = db.pending_cluster_representative(conn, matched)
                if incumbent is not None and _priority(item) > _priority(incumbent):
                    replace = incumbent["id"]
                    previous[matched] = vector
            else:
                matched = _match(vector, current, threshold)
            cluster_id = db.assign_raw_cluster(
                conn, item["id"], matched, now, replace_representative=replace
            )
            cluster_ids.add(cluster_id)
            if matched is None:
                result.created += 1
                if vector:
                    current[cluster_id] = vector
            else:
                result.merged += 1
        result.cluster_ids = sorted(cluster_ids)
        if on_complete is not None:
            on_complete(result, conn)
    return result

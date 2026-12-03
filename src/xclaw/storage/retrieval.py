"""Hybrid BM25 + sqlite-vec retrieval with RRF fusion, time decay, and feedback weighting."""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from xclaw.config import Settings
from xclaw.llm.embeddings import EMBEDDING_BATCH_SIZE, EmbeddingProvider, validate_embeddings
from xclaw.models import DocumentTier
from xclaw.storage.db import Database

RetrievalMode = Literal["hybrid", "bm25", "vector"]
EMBEDDING_REQUIRED = "Configure XCLAW_EMBED_API_KEY in .env to use vector retrieval."
_RELAXED_BM25_WEIGHT = 0.5


@dataclass(frozen=True)
class RetrievalHit:
    doc_id: str
    chunk_index: int
    title: str
    content: str
    source_url: str
    vault_path: str
    doc_tier: str
    score: float
    bm25_rank: int | None = None
    vector_rank: int | None = None
    vector_similarity: float | None = None
    time_decay: float = 1.0
    feedback_net: int = 0
    published_at: str | None = None
    created_at: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "chunk_index": self.chunk_index,
            "title": self.title,
            "content": self.content,
            "source_url": self.source_url,
            "vault_path": self.vault_path,
            "doc_tier": self.doc_tier,
            "score": round(self.score, 6),
            "bm25_rank": self.bm25_rank,
            "vector_rank": self.vector_rank,
            "vector_similarity": (
                round(self.vector_similarity, 4) if self.vector_similarity is not None else None
            ),
            "time_decay": round(self.time_decay, 4),
            "feedback_net": self.feedback_net,
        }


def compute_time_decay(timestamp: str | None, *, now: datetime, half_life_days: float) -> float:
    """Compute exponential recency decay in (0, 1] with configurable half-life."""
    if not timestamp:
        return 1.0
    try:
        dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return 1.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    age_days = max(0.0, (now - dt).total_seconds() / 86400.0)
    return 0.5 ** (age_days / half_life_days)


def compute_feedback_multiplier(net_feedback: int, *, weight: float) -> float:
    """Apply bounded feedback boost/penalty using tanh so spam clicks stay bounded."""
    if net_feedback == 0 or weight == 0.0:
        return 1.0
    return 1.0 + weight * math.tanh(net_feedback / 2.0)


async def index_document_chunks(
    db: Database,
    provider: EmbeddingProvider,
    model: str,
    *,
    run_id: str,
    doc_ids: list[str] | None = None,
    include_inbox: bool = False,
) -> int:
    """Embed chunks missing float32 vectors for the configured model."""
    indexed = 0
    after_chunk_id = 0
    while batch := db.list_unembedded_chunks(
        model,
        include_inbox=include_inbox,
        doc_ids=doc_ids,
        limit=EMBEDDING_BATCH_SIZE,
        after_chunk_id=after_chunk_id,
    ):
        texts = [f"{row['title']}\n\n{row['content']}".strip() or row["doc_id"] for row in batch]
        vectors = await provider.embed(texts, run_id=run_id)
        validate_embeddings(vectors, len(batch))
        indexed += db.save_chunk_embeddings(
            model, dict(zip((row["chunk_id"] for row in batch), vectors, strict=True))
        )
        after_chunk_id = batch[-1]["chunk_id"]
    return indexed


class HybridRetriever:
    """Combines FTS5 BM25 and sqlite-vec dense recall via RRF + time decay + feedback."""

    def __init__(self, db: Database, settings: Settings) -> None:
        self._db = db
        self._settings = settings

    async def search(
        self,
        query: str,
        *,
        mode: RetrievalMode = "hybrid",
        limit: int = 5,
        include_inbox: bool = False,
        doc_tier: DocumentTier | None = None,
        distinct_documents: bool = True,
        provider: EmbeddingProvider | None = None,
        run_id: str = "retrieval",
        now: datetime | None = None,
    ) -> list[RetrievalHit]:
        if mode == "vector" and provider is None:
            raise ValueError(EMBEDDING_REQUIRED)
        if not query.strip() or limit < 1:
            return []
        now = now or datetime.now(UTC)
        candidate_limit = max(limit * 4, 20)

        filters = {
            "limit": candidate_limit,
            "include_inbox": include_inbox,
            "doc_tier": doc_tier,
            "distinct_documents": distinct_documents,
        }

        key_fn = (
            (lambda row: row["doc_id"])
            if distinct_documents
            else (lambda row: (row["doc_id"], row["chunk_index"]))
        )

        def lexical() -> tuple[list[dict[str, Any]], int]:
            rows = self._db.search_fts(query, **filters)
            strict_count = len(rows)
            if strict_count >= limit:
                return rows, strict_count
            strict_keys = {key_fn(row) for row in rows}
            relaxed_filters = {**filters, "limit": limit}
            relaxed = self._db.search_fts(query, match_any=True, **relaxed_filters)
            rows.extend(row for row in relaxed if key_fn(row) not in strict_keys)
            return rows[:limit], strict_count

        async def dense() -> list[dict[str, Any]]:
            if provider is None or not await asyncio.to_thread(
                self._db.has_chunk_embeddings,
                self._settings.embed_model,
                include_inbox=include_inbox,
                doc_tier=doc_tier,
            ):
                return []
            vectors = await provider.embed([query], run_id=run_id)
            validate_embeddings(vectors, 1)
            return await asyncio.to_thread(
                self._db.search_vector, vectors[0], self._settings.embed_model, **filters
            )

        if mode == "hybrid" and provider is not None:
            tasks = (asyncio.create_task(asyncio.to_thread(lexical)), asyncio.create_task(dense()))
            try:
                (bm25_rows, strict_count), vec_rows = await asyncio.gather(*tasks)
            except BaseException:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
        elif mode != "vector":
            bm25_rows, strict_count = await asyncio.to_thread(lexical)
            vec_rows = []
        else:
            bm25_rows, vec_rows = [], await dense()
            strict_count = 0

        if not bm25_rows and not vec_rows:
            return []

        merged: dict[Any, dict[str, Any]] = {}
        for rank_idx, row in enumerate(bm25_rows, start=1):
            key = key_fn(row)
            entry = merged.setdefault(key, {"row": row, "bm25_rank": None, "vector_rank": None})
            entry["bm25_rank"] = rank_idx
        for rank_idx, row in enumerate(vec_rows, start=1):
            key = key_fn(row)
            entry = merged.setdefault(key, {"row": row, "bm25_rank": None, "vector_rank": None})
            entry["vector_rank"] = rank_idx
            entry["vector_similarity"] = float(row["similarity"])

        doc_ids = [entry["row"]["doc_id"] for entry in merged.values()]
        feedback_map = await asyncio.to_thread(self._db.get_feedback_scores, doc_ids)

        rrf_k = self._settings.rrf_k
        decay_weight = self._settings.retrieval_time_decay_weight
        half_life = self._settings.retrieval_time_decay_half_life_days
        fb_weight = self._settings.retrieval_feedback_weight

        hits: list[RetrievalHit] = []
        for entry in merged.values():
            row = entry["row"]
            bm25_rank = entry["bm25_rank"]
            vector_rank = entry["vector_rank"]
            rrf_score = 0.0
            if bm25_rank is not None:
                # Partial matches can support dense evidence, with less weight than strict BM25.
                bm25_weight = _RELAXED_BM25_WEIGHT if vec_rows and bm25_rank > strict_count else 1.0
                rrf_score += bm25_weight / (rrf_k + bm25_rank)
            if vector_rank is not None:
                rrf_score += 1.0 / (rrf_k + vector_rank)

            ref_ts = row.get("published_at") or row.get("created_at")
            decay = compute_time_decay(ref_ts, now=now, half_life_days=half_life)
            recency_factor = (1.0 - decay_weight) + decay_weight * decay

            net_fb = feedback_map.get(row["doc_id"], 0)
            fb_factor = compute_feedback_multiplier(net_fb, weight=fb_weight)

            final_score = rrf_score * recency_factor * fb_factor
            hits.append(
                RetrievalHit(
                    doc_id=row["doc_id"],
                    chunk_index=row["chunk_index"],
                    title=row["title"],
                    content=row["content"],
                    source_url=row["source_url"],
                    vault_path=row["vault_path"],
                    doc_tier=row.get("doc_tier", DocumentTier.NOTE.value),
                    score=final_score,
                    bm25_rank=bm25_rank,
                    vector_rank=vector_rank,
                    vector_similarity=entry.get("vector_similarity"),
                    time_decay=decay,
                    feedback_net=net_fb,
                    published_at=row.get("published_at"),
                    created_at=row.get("created_at"),
                )
            )

        hits.sort(
            key=lambda h: (
                not vec_rows and h.bm25_rank is not None and h.bm25_rank > strict_count,
                -h.score,
                h.doc_id,
                h.chunk_index,
            )
        )
        return hits[:limit]

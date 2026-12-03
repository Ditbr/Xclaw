"""Shared L0/L1 workflow for digest and preview."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from xclaw.config import Settings
from xclaw.llm.embeddings import EmbeddingProvider, OpenAIEmbeddingProvider, embedding_client
from xclaw.llm.router import ModelRouter
from xclaw.pipeline.dedup import DedupResult, run_dedup
from xclaw.pipeline.triage import TriageResult, run_triage
from xclaw.storage.db import Database


@dataclass
class IntakeResult:
    inputs: int
    dedup: DedupResult
    triage: TriageResult


@asynccontextmanager
async def intake_embeddings(
    settings: Settings, db: Database, *, has_items: bool
) -> AsyncIterator[EmbeddingProvider | None]:
    client = embedding_client(settings) if has_items else None
    if client is None:
        yield None
    else:
        async with client:
            yield OpenAIEmbeddingProvider(client, db, settings.embed_model)


async def run_intake(
    db: Database,
    router: ModelRouter,
    settings: Settings,
    *,
    run_id: str,
    limit: int | None = None,
) -> IntakeResult:
    items = db.list_unscored_raw_items(limit=limit)
    if items and settings.l1_api_key.strip() in {"", "your_api_key_here"}:
        raise ValueError("Configure XCLAW_L1_API_KEY in .env to run L1 scoring.")

    async with intake_embeddings(settings, db, has_items=bool(items)) as provider:
        dedup = await run_dedup(
            db,
            provider,
            model=settings.embed_model,
            run_id=run_id,
            raw_item_ids=[item["id"] for item in items],
            threshold=settings.dedup_similarity_threshold,
            window_days=settings.dedup_window_days,
        )
    triage = await run_triage(db, router, settings, cluster_ids=dedup.cluster_ids, run_id=run_id)
    return IntakeResult(len(items), dedup, triage)

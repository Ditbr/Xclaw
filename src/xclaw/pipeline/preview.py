"""Run the first two funnel stages on a temporary copy of the knowledge base."""

from __future__ import annotations

from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from xclaw.config import Settings
from xclaw.llm.embeddings import OpenAIEmbeddingProvider, embedding_client
from xclaw.llm.router import ModelRouter
from xclaw.pipeline.dedup import DedupResult, run_dedup
from xclaw.pipeline.triage import TriageResult, run_triage
from xclaw.storage.db import Database


@dataclass
class FunnelPreview:
    inputs: int
    dedup: DedupResult
    triage: TriageResult
    prompt_tokens: int
    completion_tokens: int


async def preview_funnel(settings: Settings, *, limit: int | None = None) -> FunnelPreview:
    run_id = f"preview-{uuid4().hex[:12]}"
    with TemporaryDirectory(prefix="xclaw-preview-") as directory:
        db = Database(Path(directory) / "preview.db")
        if settings.db_path.is_file():
            with Database(settings.db_path).connect() as original, db.connect() as copy:
                original.backup(copy)
        db.init_schema()
        items = db.list_unscored_raw_items(limit=limit)
        if items and settings.l1_api_key.strip() in {"", "your_api_key_here"}:
            raise ValueError("Configure XCLAW_L1_API_KEY in .env to preview L1 scoring.")

        async with AsyncExitStack() as stack:
            client = embedding_client(settings) if items else None
            provider = None
            if client is not None:
                await stack.enter_async_context(client)
                provider = OpenAIEmbeddingProvider(client, db, settings.embed_model)
            dedup = await run_dedup(
                db,
                provider,
                model=settings.embed_model,
                run_id=run_id,
                raw_item_ids=[item["id"] for item in items],
                threshold=settings.dedup_similarity_threshold,
                window_days=settings.dedup_window_days,
            )
            router = await stack.enter_async_context(ModelRouter(settings, db))
            triage = await run_triage(
                db, router, settings, cluster_ids=dedup.cluster_ids, run_id=run_id
            )
        with db.connect() as conn:
            prompt, completion = conn.execute(
                """
                SELECT COALESCE(SUM(prompt_tokens), 0), COALESCE(SUM(completion_tokens), 0)
                FROM traces WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
        return FunnelPreview(len(items), dedup, triage, prompt, completion)

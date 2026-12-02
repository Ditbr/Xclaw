"""Run a digest from collected intelligence in the local database."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from xclaw.config import Settings
from xclaw.llm.router import ModelRouter
from xclaw.models import DigestStats, DocumentRecord
from xclaw.pipeline.intake import run_intake
from xclaw.pipeline.synthesize import run_synthesis
from xclaw.storage.db import Database
from xclaw.storage.vault import MarkdownVault


@dataclass
class DigestResult:
    run_id: str
    digest: DocumentRecord | None
    notes: list[DocumentRecord]
    stats: DigestStats


async def run_digest(
    db: Database, vault: MarkdownVault, settings: Settings, *, limit: int | None = None
) -> DigestResult:
    now = datetime.now(UTC)
    run_id = uuid4().hex[:12]
    if settings.l2_api_key.strip() in {"", "your_api_key_here"} and (
        db.list_unscored_raw_items(limit=1)
        or db.list_l2_candidates(
            min_score=settings.l1_min_score,
            cutoff=now - timedelta(days=settings.l2_candidate_window_days),
            limit=1,
        )
    ):
        raise ValueError("Configure XCLAW_L2_API_KEY in .env to run L2 synthesis.")

    db.record_pipeline_run(run_id, "digest", "running")
    try:
        async with ModelRouter(settings, db) as router:
            intake = await run_intake(db, router, settings, run_id=run_id, limit=limit)
            selected = intake.triage.selected_cluster_ids
            notes = await run_synthesis(
                db, vault, router, cluster_ids=selected, run_id=run_id, now=now
            )
        stats = DigestStats(
            fetched=0,
            input_items=intake.inputs,
            clusters_created=intake.dedup.created,
            merged=intake.dedup.merged,
            semantic_dedup=intake.dedup.semantic_dedup,
            filtered=intake.triage.filtered,
            failed=intake.triage.failed,
            selected=len(selected),
            synthesized=len(notes),
            **db.get_run_usage(run_id),
        )
        digest = None
        if notes:
            digest, chunks = vault.build_digest(run_id, notes, stats, now=now)
            db.upsert_document_with_chunks(digest, chunks)
            vault.write_digest(digest)
    except Exception as error:
        db.record_pipeline_run(run_id, "digest", "failed", error=type(error).__name__)
        raise
    db.record_pipeline_run(
        run_id,
        "digest",
        "completed",
        stats={**stats.model_dump(), "digest_doc_id": digest.doc_id if digest else None},
    )
    return DigestResult(run_id, digest, notes, stats)

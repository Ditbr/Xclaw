"""Run the first two funnel stages on a temporary copy of the knowledge base."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from xclaw.config import Settings
from xclaw.llm.router import ModelRouter
from xclaw.pipeline.intake import IntakeResult, run_intake
from xclaw.storage.db import Database


@dataclass
class FunnelPreview(IntakeResult):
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
        async with ModelRouter(settings, db) as router:
            intake = await run_intake(db, router, settings, run_id=run_id, limit=limit)
        usage = db.get_run_usage(run_id)
        return FunnelPreview(
            intake.inputs,
            intake.dedup,
            intake.triage,
            usage["prompt_tokens"],
            usage["completion_tokens"],
        )

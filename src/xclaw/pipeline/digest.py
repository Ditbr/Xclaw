"""Run a checkpointed digest from intelligence in the local database."""

from __future__ import annotations

from xclaw.config import Settings
from xclaw.pipeline.heartbeat import DigestResult, Heartbeat
from xclaw.storage.db import Database
from xclaw.storage.vault import MarkdownVault


async def run_digest(
    db: Database, vault: MarkdownVault, settings: Settings, *, limit: int | None = None
) -> DigestResult:
    return await Heartbeat(db, vault, settings).run_once(limit=limit, digest_only=True)

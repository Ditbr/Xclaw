"""Collector registry and concurrent ingestion runner."""

from __future__ import annotations

import asyncio
import uuid

import httpx

from xclaw.collectors.arxiv import ArxivCollector
from xclaw.collectors.base import BaseCollector
from xclaw.collectors.github import GitHubReleasesCollector
from xclaw.collectors.rss import RSSCollector
from xclaw.config import Settings
from xclaw.models import CollectionStats, SourceConfig, SourceType
from xclaw.storage.db import Database
from xclaw.storage.vault import MarkdownVault


class CollectorRegistry:
    """Maps SourceType to a concrete BaseCollector implementation."""

    def __init__(self) -> None:
        self._collectors: dict[SourceType, BaseCollector] = {}

    def register(self, source_type: SourceType, collector: BaseCollector) -> None:
        self._collectors[source_type] = collector

    def get(self, source_type: SourceType) -> BaseCollector:
        if source_type not in self._collectors:
            raise KeyError(f"No collector registered for source type: {source_type}")
        return self._collectors[source_type]


def create_default_registry(settings: Settings) -> CollectorRegistry:
    registry = CollectorRegistry()
    registry.register(SourceType.ARXIV, ArxivCollector())
    registry.register(SourceType.GITHUB_RELEASES, GitHubReleasesCollector(settings.github_token))
    registry.register(SourceType.RSS, RSSCollector())
    return registry


async def run_collection(
    sources: list[SourceConfig],
    db: Database,
    vault: MarkdownVault,
    registry: CollectorRegistry,
    *,
    timeout_seconds: float = 20.0,
    max_concurrency: int = 4,
    write_vault: bool = True,
    client: httpx.AsyncClient | None = None,
) -> list[CollectionStats]:
    """Run all enabled collectors concurrently with semaphore throttling and DB persistence."""
    run_id = f"collect-{uuid.uuid4().hex[:12]}"
    db.record_pipeline_run(run_id, "collect", "running")

    enabled_sources = [s for s in sources if s.enabled]
    for source in sources:
        db.upsert_source(source)

    semaphore = asyncio.Semaphore(max(1, max_concurrency))

    async def _collect_one(
        source: SourceConfig, http_client: httpx.AsyncClient
    ) -> CollectionStats:
        stats = CollectionStats(source_id=source.id, source_name=source.name)
        async with semaphore:
            try:
                collector = registry.get(source.type)
                items = await collector.fetch(source, http_client)
                stats.fetched = len(items)
                for item in items:
                    row_id, inserted = db.insert_raw_item(item)
                    if inserted:
                        stats.inserted += 1
                        if write_vault:
                            doc, chunks = vault.write_inbox_note(item, raw_item_id=row_id)
                            db.upsert_document_with_chunks(doc, chunks)
                            stats.vault_written += 1
                    else:
                        stats.skipped_duplicate += 1
                db.mark_source_fetched(source.id)
            except Exception as exc:
                stats.error = f"{type(exc).__name__}: {exc}"
        return stats

    if client is not None:
        all_stats = list(
            await asyncio.gather(*(_collect_one(s, client) for s in enabled_sources))
        )
    else:
        async with httpx.AsyncClient(timeout=timeout_seconds) as managed_client:
            all_stats = list(
                await asyncio.gather(
                    *(_collect_one(s, managed_client) for s in enabled_sources)
                )
            )

    summary = {
        "sources": len(enabled_sources),
        "fetched": sum(s.fetched for s in all_stats),
        "inserted": sum(s.inserted for s in all_stats),
        "skipped_duplicate": sum(s.skipped_duplicate for s in all_stats),
        "vault_written": sum(s.vault_written for s in all_stats),
        "errors": [s.model_dump() for s in all_stats if s.error],
    }
    status = "completed" if not summary["errors"] else "completed_with_errors"
    db.record_pipeline_run(run_id, "collect", status, stats=summary)
    return all_stats

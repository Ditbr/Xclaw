"""Collector registry and concurrent ingestion runner."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import httpx

from xclaw.collectors.arxiv import ArxivCollector
from xclaw.collectors.base import BaseCollector
from xclaw.collectors.github import GitHubReleasesCollector
from xclaw.collectors.rss import RSSCollector
from xclaw.config import Settings
from xclaw.models import CollectionStats, SourceConfig, SourceType
from xclaw.network_policy import resolve_outbound_route_async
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
    registry.register(SourceType.RSS, RSSCollector(
        timeout_seconds=settings.http_timeout_seconds, proxy_url=settings.outbound_proxy_url,
    ))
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
    index_inbox: bool = False,
    client: httpx.AsyncClient | None = None,
    record_run: bool = True,
    max_age_days: int | None = None,
    now: datetime | None = None,
    settings: Settings | None = None,
) -> list[CollectionStats]:
    """Run all enabled collectors concurrently with semaphore throttling and DB persistence."""
    if index_inbox and not write_vault:
        raise ValueError("Indexing inbox requires writing the vault")
    mode = "index" if index_inbox else "vault" if write_vault else "raw"
    route = await resolve_outbound_route_async(settings, db) if settings is not None else None
    if record_run:
        run_id = f"collect-{uuid.uuid4().hex[:12]}"
        db.record_pipeline_run(run_id, "collect", "running")

    enabled_sources = [source for source in sources if db.upsert_source(source)]

    semaphore = asyncio.Semaphore(max(1, max_concurrency))
    reference_time = now or datetime.now(UTC)
    if reference_time.tzinfo is None:
        reference_time = reference_time.replace(tzinfo=UTC)
    else:
        reference_time = reference_time.astimezone(UTC)

    async def _collect_one(
        source: SourceConfig, http_client: httpx.AsyncClient
    ) -> CollectionStats:
        stats = CollectionStats(source_id=source.id, source_name=source.name)
        async with semaphore:
            try:
                window = max_age_days
                if "max_age_days" in source.params:
                    window = source.params.get("max_age_days")
                    if type(window) is not int or window < 0:
                        raise ValueError("params.max_age_days must be a non-negative integer")
                cutoff = (
                    reference_time - timedelta(days=window)
                    if window is not None and window > 0
                    else None
                )
                collector = registry.get(source.type)
                cache_key = None
                repo_etags = None
                if isinstance(collector, GitHubReleasesCollector):
                    cache_key = collector.cache_key(source, mode)
                    if cutoff is not None:
                        # A different window can admit releases previously skipped for age.
                        cache_key = f"{cache_key}:max_age_days={window}"
                    releases = await collector.fetch_releases(
                        source, http_client, etags=db.get_source_etags(source.id, cache_key)
                    )
                    items = releases.items
                    repo_etags = releases.etags
                    stats.repo_errors = releases.repo_errors
                    if stats.repo_errors and not repo_etags:
                        stats.error = "All GitHub repository requests failed"
                        return stats
                elif isinstance(collector, RSSCollector):
                    if route is not None and route.selected:
                        items = await collector.fetch(source, http_client, route=route)
                    else:
                        items = await collector.fetch(source, http_client)
                else:
                    items = await collector.fetch(source, http_client)
                stats.fetched = len(items)
                for item in items:
                    published = item.published_at
                    if cutoff is not None and published is not None:
                        published_utc = (
                            published.replace(tzinfo=UTC)
                            if published.tzinfo is None
                            else published.astimezone(UTC)
                        )
                        if published_utc < cutoff:
                            stats.skipped_stale += 1
                            continue
                    row_id, inserted = db.insert_raw_item(item)
                    if inserted:
                        stats.inserted += 1
                    else:
                        stats.skipped_duplicate += 1
                    if row_id is None:
                        raise RuntimeError(f"Could not store raw item {item.url}")
                    if not write_vault:
                        continue
                    if not inserted:
                        item = item.model_copy(update=db.get_inbox_metadata(row_id))
                    needs_index = index_inbox and not db.has_document(vault.inbox_doc_id(item))
                    if needs_index or not vault.inbox_path(item).is_file():
                        doc, chunks = vault.write_inbox_note(item, raw_item_id=row_id)
                        stats.vault_written += 1
                        if needs_index:
                            db.upsert_document_with_chunks(doc, chunks)
                db.mark_source_fetched(source.id, cache_key=cache_key, repo_etags=repo_etags)
            except Exception as exc:
                stats.error = f"{type(exc).__name__}: {exc}"
        return stats

    if client is not None:
        all_stats = list(
            await asyncio.gather(*(_collect_one(s, client) for s in enabled_sources))
        )
    else:
        options = route.client_kwargs() if route is not None else {}
        async with httpx.AsyncClient(timeout=timeout_seconds, **options) as managed_client:
            all_stats = list(
                await asyncio.gather(
                    *(_collect_one(s, managed_client) for s in enabled_sources)
                )
            )

    if record_run:
        summary = {
            "sources": len(enabled_sources),
            "fetched": sum(s.fetched for s in all_stats),
            "inserted": sum(s.inserted for s in all_stats),
            "skipped_duplicate": sum(s.skipped_duplicate for s in all_stats),
            "skipped_stale": sum(s.skipped_stale for s in all_stats),
            "vault_written": sum(s.vault_written for s in all_stats),
            "errors": [s.model_dump() for s in all_stats if s.error or s.repo_errors],
        }
        status = "completed" if not summary["errors"] else "completed_with_errors"
        db.record_pipeline_run(run_id, "collect", status, stats=summary)
    return all_stats

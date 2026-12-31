"""Checkpointed intelligence runs and single-instance heartbeat scheduling."""

from __future__ import annotations

import asyncio
import fcntl
import inspect
import logging
import signal
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, field
from datetime import datetime
from sqlite3 import Connection
from threading import current_thread, main_thread
from typing import Any
from uuid import uuid4

from xclaw.collectors.registry import create_default_registry, run_collection
from xclaw.config import Settings, load_effective_sources
from xclaw.llm.embeddings import EmbeddingProvider
from xclaw.llm.router import ModelRouter
from xclaw.models import DigestStats, DocumentRecord, RawItemStatus
from xclaw.pipeline.dedup import DedupResult, run_dedup
from xclaw.pipeline.errors import HeartbeatBusy as HeartbeatBusy
from xclaw.pipeline.intake import intake_embeddings
from xclaw.pipeline.synthesize import _run_synthesis_workers, run_synthesis
from xclaw.pipeline.triage import run_triage
from xclaw.storage.db import Database, raw_item_from_row
from xclaw.storage.retrieval import index_document_chunks
from xclaw.storage.vault import MarkdownVault

logger = logging.getLogger(__name__)

_MISSING_KEYS = {"", "your_api_key_here"}
_RETRY_BASE_SECONDS = 15 * 60
_MAX_AUTO_RESUME_ATTEMPTS = 2


@dataclass
class DigestResult:
    run_id: str
    digest: DocumentRecord | None
    notes: list[DocumentRecord]
    stats: DigestStats
    source_errors: list[dict[str, str]] = field(default_factory=list)


class HeartbeatInterrupted(RuntimeError):
    def __init__(self, signum: int) -> None:
        self.signum = signum
        super().__init__(f"Pipeline stopped by {signal.Signals(signum).name}.")


@contextmanager
def _handle_stop_signals() -> Iterator[None]:
    if current_thread() is not main_thread():
        yield
        return

    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    assert task is not None
    received = None

    def stop(signum: int, _frame: Any) -> None:
        nonlocal received
        if received is None:
            received = signum
            loop.call_soon_threadsafe(task.cancel)

    signals = (signal.SIGINT, signal.SIGTERM)
    previous = {signum: signal.signal(signum, stop) for signum in signals}
    try:
        yield
    except asyncio.CancelledError as error:
        if received is None:
            raise
        interrupted = HeartbeatInterrupted(received)
        for note in getattr(error, "__notes__", ()):
            interrupted.add_note(note)
        raise interrupted from None
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


class Heartbeat:
    def __init__(self, db: Database, vault: MarkdownVault, settings: Settings) -> None:
        self.db = db
        self.vault = vault
        self.settings = settings
        self._last_run_id: str | None = None

    @contextmanager
    def _lock(self) -> Iterator[None]:
        path = self.settings.data_dir / ".heartbeat.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise HeartbeatBusy(
                    f"Another pipeline owns the heartbeat lock at {path}."
                ) from error
            yield

    async def run_once(
        self, *, limit: int | None = None, digest_only: bool = False, handle_signals: bool = True
    ) -> DigestResult:
        with self._lock(), (_handle_stop_signals() if handle_signals else nullcontext()):
            return await self._start(limit, digest_only=digest_only)

    async def run_forever(
        self,
        *,
        interval_minutes: int | None = None,
        limit: int | None = None,
        on_result: Callable[[DigestResult], Awaitable[None] | None] | None = None,
        handle_signals: bool = True,
        lock_between_runs: bool = True,
    ) -> None:
        interval = (
            self.settings.heartbeat_interval_minutes
            if interval_minutes is None
            else interval_minutes
        )
        if interval < 1:
            raise ValueError("Heartbeat interval must be at least one minute.")
        pending_resume_run_id: str | None = None
        resume_attempts = 0
        consecutive_failures = 0
        with (
            self._lock() if lock_between_runs else nullcontext(),
            _handle_stop_signals() if handle_signals else nullcontext(),
        ):
            while True:
                active_run_id = None
                retry_seconds = None
                with nullcontext() if lock_between_runs else self._lock():
                    try:
                        self._last_run_id = None
                        if pending_resume_run_id is not None and self._is_resumable(
                            pending_resume_run_id
                        ):
                            active_run_id = pending_resume_run_id
                            result = await self._resume_unlocked(active_run_id)
                        else:
                            pending_resume_run_id = None
                            resume_attempts = 0
                            result = await self._start(limit, digest_only=False)
                    except (HeartbeatBusy, HeartbeatInterrupted):
                        raise
                    except Exception:
                        consecutive_failures += 1
                        failed_run_id = active_run_id or self._last_run_id
                        if (
                            failed_run_id
                            and self._is_resumable(failed_run_id)
                            and resume_attempts < _MAX_AUTO_RESUME_ATTEMPTS
                        ):
                            pending_resume_run_id = failed_run_id
                            resume_attempts += 1
                        else:
                            pending_resume_run_id = None
                            resume_attempts = 0
                        retry_seconds = min(
                            interval * 60, _RETRY_BASE_SECONDS * (2 ** (consecutive_failures - 1))
                        )
                        logger.exception(
                            "Heartbeat cycle failed (attempt %s, next_resume=%s); "
                            "retrying in %.0f second(s)",
                            consecutive_failures, pending_resume_run_id, retry_seconds,
                        )
                if retry_seconds is not None:
                    await asyncio.sleep(retry_seconds)
                    continue

                pending_resume_run_id = None
                resume_attempts = 0
                consecutive_failures = 0
                if on_result is not None:
                    try:
                        delivery = on_result(result)
                        if inspect.isawaitable(delivery):
                            await delivery
                    except (HeartbeatBusy, HeartbeatInterrupted):
                        raise
                    except Exception:
                        logger.exception(
                            "Heartbeat result callback failed for run %s",
                            getattr(result, "run_id", None),
                        )
                await asyncio.sleep(interval * 60)

    async def resume(
        self, run_id: str | None = None, *, handle_signals: bool = True
    ) -> DigestResult:
        """Resume an explicit run, or the newest unfinished checkpointed run."""
        with self._lock(), (_handle_stop_signals() if handle_signals else nullcontext()):
            return await self._resume_unlocked(run_id)

    async def _resume_unlocked(self, run_id: str | None = None) -> DigestResult:
        run = (
            self.db.get_latest_resumable_run()
            if run_id is None
            else self.db.get_pipeline_run(run_id)
        )
        if run is None:
            if run_id is None:
                raise ValueError("No resumable pipeline run found.")
            raise ValueError(f"Pipeline run {run_id} was not found.")
        run_id = run["run_id"]
        checkpoints = self.db.load_checkpoints(run_id)
        if (
            run["pipeline_type"] not in {"digest", "heartbeat"}
            or run["status"] not in {"running", "failed", "interrupted"}
            or "collect" not in checkpoints
        ):
            raise ValueError(f"Pipeline run {run_id} is not resumable ({run['status']}).")
        self.db.record_pipeline_run(run_id, run["pipeline_type"], "running")
        return await self._execute(
            run_id, run["pipeline_type"], datetime.fromisoformat(run["started_at"]), checkpoints
        )

    def _is_resumable(self, run_id: str) -> bool:
        run = self.db.get_pipeline_run(run_id)
        return (
            run is not None
            and run["pipeline_type"] in {"digest", "heartbeat"}
            and run["status"] in {"running", "failed", "interrupted"}
            and "collect" in self.db.load_checkpoints(run_id)
        )

    async def _start(self, limit: int | None, *, digest_only: bool) -> DigestResult:
        if limit is not None and limit < 1:
            raise ValueError("Pipeline limit must be at least one item.")
        run_id = uuid4().hex[:12]
        pipeline_type = "digest" if digest_only else "heartbeat"
        collect = {"limit": limit}
        self.db.record_pipeline_run(
            run_id, pipeline_type, "running", initial_checkpoint=("collect", collect)
        )
        self._last_run_id = run_id
        run = self.db.get_pipeline_run(run_id)
        assert run is not None
        started_at = datetime.fromisoformat(run["started_at"])
        return await self._execute(run_id, pipeline_type, started_at, {"collect": collect})

    async def _execute(
        self,
        run_id: str,
        pipeline_type: str,
        now: datetime,
        checkpoints: dict[str, dict[str, Any]],
    ) -> DigestResult:
        completed: dict[str, str] = {}
        try:
            completed = checkpoints.get("synthesize", {}).get("completed_clusters", {})
            collect = checkpoints["collect"]
            if "raw_item_ids" not in collect:
                collect = await self._collect(run_id, collect["limit"], pipeline_type)
            raw_item_ids = collect["raw_item_ids"]
            source_errors = [
                {
                    "source_id": source["source_id"],
                    "name": source["source_name"],
                    "error": str(error)[:240],
                }
                for source in collect.get("sources", [])
                if (error := source.get("error"))
            ]

            dedup = checkpoints.get("dedup")
            if dedup is None:
                self._check_intake_keys(raw_item_ids)
                dedup = await self._dedup(run_id, raw_item_ids, now)

            triage = checkpoints.get("triage", {})
            if "selected_cluster_ids" not in triage or any(
                str(cluster_id) not in completed for cluster_id in triage["selected_cluster_ids"]
            ):
                async with ModelRouter(self.settings, self.db) as router:
                    if "selected_cluster_ids" not in triage:
                        triage = await self._triage(run_id, dedup["cluster_ids"], triage, router)
                    selected = triage["selected_cluster_ids"]
                    async with intake_embeddings(
                        self.settings, self.db, has_items=bool(selected)
                    ) as provider:
                        await self._synthesize(run_id, selected, completed, router, now, provider)

            notes = []
            for cluster_id in triage["selected_cluster_ids"]:
                doc_id = completed[str(cluster_id)]
                note = self.db.get_document_record(doc_id)
                if note is None:
                    raise ValueError(f"Checkpointed note {doc_id} is missing.")
                notes.append(note)

            stats = DigestStats(
                fetched=collect["fetched"],
                input_items=len(raw_item_ids),
                clusters_created=dedup["created"],
                merged=dedup["merged"],
                semantic_dedup=dedup["semantic_dedup"],
                filtered=triage["filtered"],
                failed=triage["failed"],
                selected=len(triage["selected_cluster_ids"]),
                synthesized=len(notes),
                **self.db.get_run_usage(run_id),
            )
            digest_state = checkpoints.get("digest")
            if digest_state is None:
                digest = self._publish_digest(run_id, notes, stats, now)
                digest_state = {
                    "digest_doc_id": digest.doc_id if digest else None,
                    "path": digest.vault_path if digest else None,
                }
                self.db.save_checkpoint(run_id, "digest", digest_state)
            else:
                doc_id = digest_state["digest_doc_id"]
                digest = self.db.get_document_record(doc_id) if doc_id else None
                if doc_id and digest is None:
                    raise ValueError(f"Checkpointed digest {doc_id} is missing.")

            doc_ids = [note.doc_id for note in notes]
            if digest is not None:
                doc_ids.append(digest.doc_id)
            if doc_ids and await self._index_vectors(run_id, doc_ids):
                stats = stats.model_copy(update=self.db.get_run_usage(run_id))

            stats = await self._backfill_vectors(run_id, stats)
            self.db.record_pipeline_run(
                run_id, pipeline_type, "completed", stats={**stats.model_dump(), **digest_state}
            )
            try:
                self.db.prune_telemetry(
                    checkpoint_retention_days=self.settings.checkpoint_retention_days,
                    trace_retention_days=self.settings.trace_retention_days,
                )
            except Exception as error:
                logger.warning("Telemetry pruning failed for run %s (%s)",
                               run_id, type(error).__name__)
        except (asyncio.CancelledError, Exception) as error:
            cancelled = isinstance(error, asyncio.CancelledError)
            self.db.record_pipeline_run(
                run_id,
                pipeline_type,
                "interrupted" if cancelled else "failed",
                error=type(error).__name__,
            )
            error.add_note(f"Continue this run with xclaw resume {run_id}.")
            if completed and not cancelled:
                await self._index_partial_vectors(run_id, completed)
            raise
        return DigestResult(run_id, digest, notes, stats, source_errors=source_errors)

    async def _index_vectors(self, run_id: str, doc_ids: list[str]) -> bool:
        async with intake_embeddings(self.settings, self.db, has_items=True) as embed:
            if embed is None:
                return False
            await index_document_chunks(
                self.db, embed, self.settings.embed_model,
                run_id=run_id, doc_ids=list(dict.fromkeys(doc_ids)),
            )
            return True

    async def _index_partial_vectors(self, run_id: str, completed: dict[str, str]) -> None:
        try:
            await self._index_vectors(run_id, list(completed.values()))
        except Exception as error:
            logger.warning(
                "Partial vector indexing failed for run %s (%s)", run_id, type(error).__name__
            )

    async def _backfill_vectors(self, run_id: str, stats: DigestStats) -> DigestStats:
        try:
            missing = self.db.list_unembedded_chunks(
                self.settings.embed_model, include_inbox=False, limit=256
            )
            if not missing:
                return stats
            backfill_doc_ids = list(dict.fromkeys(row["doc_id"] for row in missing))
            async with intake_embeddings(self.settings, self.db, has_items=True) as embed:
                if embed is None:
                    return stats
                try:
                    await index_document_chunks(
                        self.db, embed, self.settings.embed_model,
                        run_id=run_id, doc_ids=backfill_doc_ids,
                    )
                finally:
                    # A partial batch may have incurred usage before failing.
                    stats = stats.model_copy(update=self.db.get_run_usage(run_id))
        except Exception as error:
            logger.warning("Vector backfill failed for run %s (%s)", run_id, type(error).__name__)
        return stats

    async def _collect(self, run_id: str, limit: int | None, pipeline_type: str) -> dict[str, Any]:
        collection = []
        if pipeline_type == "heartbeat":
            collection = await run_collection(
                load_effective_sources(self.settings.sources_config, self.db),
                self.db,
                self.vault,
                create_default_registry(self.settings),
                timeout_seconds=self.settings.http_timeout_seconds,
                max_concurrency=self.settings.max_concurrent_collectors,
                max_age_days=self.settings.collect_max_age_days,
                settings=self.settings,
                record_run=False,
            )
        state = {
            "limit": limit,
            "raw_item_ids": [row["id"] for row in self.db.list_unscored_raw_items(limit=limit)],
            "fetched": sum(source.fetched for source in collection),
            "sources": [source.model_dump(mode="json") for source in collection],
        }
        self.db.save_checkpoint(run_id, "collect", state)
        return state

    def _check_intake_keys(self, raw_item_ids: list[int]) -> None:
        if raw_item_ids and self.settings.l1_api_key.strip() in _MISSING_KEYS:
            raise ValueError("Configure XCLAW_L1_API_KEY in .env to run L1 scoring.")
        if raw_item_ids and self.settings.l2_api_key.strip() in _MISSING_KEYS:
            raise ValueError("Configure XCLAW_L2_API_KEY in .env to run L2 synthesis.")

    async def _dedup(self, run_id: str, raw_item_ids: list[int], now: datetime) -> dict[str, Any]:
        def save(result: DedupResult, conn: Connection) -> None:
            self.db.save_checkpoint(run_id, "dedup", asdict(result), conn=conn)

        async with intake_embeddings(self.settings, self.db, has_items=bool(raw_item_ids)) as embed:
            result = await run_dedup(
                self.db,
                embed,
                model=self.settings.embed_model,
                run_id=run_id,
                raw_item_ids=raw_item_ids,
                threshold=self.settings.dedup_similarity_threshold,
                window_days=self.settings.dedup_window_days,
                now=now,
                on_complete=save,
            )
        return asdict(result)

    async def _triage(
        self, run_id: str, cluster_ids: list[int], state: dict[str, Any], router: ModelRouter
    ) -> dict[str, Any]:
        pending_ids = [
            row["id"]
            for row in self.db.list_triage_representatives(cluster_ids)
            if row["status"] == RawItemStatus.NEW and row["l1_score"] is None
        ]
        if "pending_item_ids" not in state:
            state = {"pending_item_ids": pending_ids}
            self.db.save_checkpoint(run_id, "triage", state)
        if pending_ids and self.settings.l1_api_key.strip() in _MISSING_KEYS:
            raise ValueError("Configure XCLAW_L1_API_KEY in .env to run L1 scoring.")
        result = await run_triage(
            self.db, router, self.settings, cluster_ids=cluster_ids, run_id=run_id
        )
        pending = set(state["pending_item_ids"])
        outcomes = [row for row in result.items if row["id"] in pending]
        statuses = [row["status"] for row in outcomes]
        state = {
            **state,
            "selected_cluster_ids": result.selected_cluster_ids,
            "scored_item_ids": [row["id"] for row in outcomes if row["l1_score"] is not None],
            "filtered": statuses.count(RawItemStatus.FILTERED),
            "failed": statuses.count(RawItemStatus.FAILED),
        }
        self.db.save_checkpoint(run_id, "triage", state)
        return state

    async def _synthesize(
        self,
        run_id: str,
        selected: list[int],
        completed: dict[str, str],
        router: ModelRouter,
        now: datetime,
        provider: EmbeddingProvider | None,
    ) -> None:
        if not selected:
            self.db.save_checkpoint(run_id, "synthesize", {"completed_clusters": completed})
            return

        pending = [
            cluster_id for cluster_id in dict.fromkeys(selected) if str(cluster_id) not in completed
        ]
        checkpoint_lock = asyncio.Lock()

        async def synthesize(cluster_id: int) -> None:
            if self.settings.l2_api_key.strip() in _MISSING_KEYS:
                row = self.db.get_cluster_representative(cluster_id)
                if row is not None and not self.db.has_document(
                    self.vault.note_doc_id(raw_item_from_row(row))
                ):
                    raise ValueError("Configure XCLAW_L2_API_KEY in .env to run L2 synthesis.")
            [note] = await run_synthesis(
                self.db, self.vault, router, cluster_ids=[cluster_id], run_id=run_id, now=now,
                settings=self.settings, provider=provider,
            )
            async with checkpoint_lock:
                completed[str(cluster_id)] = note.doc_id
                self.db.save_checkpoint(
                    run_id, "synthesize", {"completed_clusters": dict(completed)}
                )

        await _run_synthesis_workers(pending, synthesize, max_workers=self.settings.l2_concurrency)

    def _publish_digest(
        self, run_id: str, notes: list[DocumentRecord], stats: DigestStats, now: datetime
    ) -> DocumentRecord | None:
        if not notes:
            return None
        digest = self.db.get_document_record(f"digest-{run_id}")
        if digest is None:
            digest, chunks = self.vault.build_digest(run_id, notes, stats, now=now)
            self.db.upsert_document_with_chunks(digest, chunks)
        self.vault.write_digest(digest)
        return digest

"""Offline recovery and scheduling tests for the durable intelligence funnel."""

from __future__ import annotations

import asyncio
import fcntl
import json
import signal
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml

from xclaw.config import Settings
from xclaw.models import CollectionStats, RawItem, RawItemStatus, SourceConfig, SourceType
from xclaw.observability.queries import overview
from xclaw.storage.db import Database
from xclaw.storage.vault import MarkdownVault


@pytest.fixture
def heartbeat(tmp_path: Path):
    pytest.importorskip("openai")
    from xclaw.pipeline.heartbeat import Heartbeat

    settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        vault_dir=tmp_path / "vault",
        sources_config=tmp_path / "sources.yaml",
        profile_path=tmp_path / "profile.md",
        l1_api_key="test-fast",
        l2_api_key="test-strong",
        embed_api_key="",
        l1_min_score=6.5,
        l2_max_items=3,
    )
    settings.sources_config.write_text("sources: []\n", encoding="utf-8")
    db = Database(settings.db_path)
    db.init_schema()
    db.upsert_source(SourceConfig(id="rss", name="Local RSS", type=SourceType.RSS))
    return Heartbeat(db, MarkdownVault(settings.vault_dir), settings)


def _insert(db: Database, number: int) -> str:
    item = RawItem(
        source_id="rss",
        source_type=SourceType.RSS,
        external_id=str(number),
        url=f"https://example.test/item/{number}",
        title=f"Agent runtime {number}",
        summary=f"A reproducible runtime change in agent release {number}.",
    )
    db.insert_raw_item(item)
    return MarkdownVault.note_doc_id(item)


def _note(schema, title: str):
    return schema(
        title=title,
        summary=f"Analysis of {title}",
        key_takeaways=["Store the cursor."],
        technical_analysis="A cursor persists the current step.",
        comparison_with_existing="",
        related_doc_ids=[],
        tags=["agent"],
    )


async def test_heartbeat_prunes_telemetry_after_completion(heartbeat):
    db = heartbeat.db
    heartbeat.settings.checkpoint_retention_days = 2
    heartbeat.settings.trace_retention_days = 3
    db.record_pipeline_run("expired", "digest", "completed", initial_checkpoint=("collect", {}))
    with db.connect() as conn:
        stamp = (datetime.now(UTC) - timedelta(days=4)).isoformat()
        conn.execute("UPDATE checkpoints SET created_at = ?", (stamp,))
        conn.execute("INSERT INTO traces (span_name, created_at) VALUES ('expired', ?)", (stamp,))

    result = await heartbeat.run_once()
    assert db.get_pipeline_run(result.run_id)["status"] == "completed"
    assert not db.load_checkpoints("expired")
    assert db.load_checkpoints(result.run_id)
    with db.connect() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM traces WHERE span_name = 'expired'"
        ).fetchone()[0]
        assert count == 0


async def test_heartbeat_keeps_completion_when_pruning_fails(heartbeat, monkeypatch, caplog):
    db = heartbeat.db

    def fail_pruning(**kwargs):
        assert db.get_pipeline_run(heartbeat._last_run_id)["status"] == "completed"
        raise RuntimeError("injected pruning failure")

    monkeypatch.setattr(db, "prune_telemetry", fail_pruning)
    result = await heartbeat.run_once()
    assert db.get_pipeline_run(result.run_id)["status"] == "completed"
    assert "Telemetry pruning failed" in caplog.text


@pytest.mark.parametrize("interruption", ["synthesis", "embedding", "cancelled"])
async def test_resume_freezes_selection_and_unifies_notes(
    heartbeat, monkeypatch, caplog, interruption,
) -> None:
    from xclaw.llm.router import ModelRouter
    from xclaw.pipeline import heartbeat as pipeline

    heartbeat.settings.l2_concurrency = 1
    db, vault = heartbeat.db, heartbeat.vault
    expected = [_insert(db, number) for number in range(1, 4)]
    calls = []
    l2_calls = []
    indexing_calls = []
    resuming = False
    cancelled = interruption == "cancelled"
    original_index = pipeline.index_document_chunks

    class Embedder:
        async def embed(self, texts, *, run_id):
            if interruption == "embedding" and not resuming:
                raise ValueError("injected embedding failure")
            return [[1.0, 0.0] for _ in texts]

    @asynccontextmanager
    async def embeddings(settings, db, *, has_items):
        yield Embedder() if has_items and db.get_document_record(expected[2]) else None

    async def index(db, embed, model, *, run_id, doc_ids):
        indexing_calls.append(doc_ids)
        return await original_index(db, embed, model, run_id=run_id, doc_ids=doc_ids)

    async def complete(self, messages, schema, *, tier, run_id, **kwargs):
        calls.append(run_id)
        payload = json.loads(messages[-1]["content"])
        if tier == "fast":
            return schema(relevance=8, novelty=8, reason="Relevant", tags=[])
        title = payload["representative"]["title"]
        l2_calls.append(title)
        if len(l2_calls) == 2:
            if cancelled:
                raise asyncio.CancelledError("injected second-cluster error")
            raise RuntimeError("injected second-cluster error")
        return _note(schema, title)

    monkeypatch.setattr(ModelRouter, "complete_structured", complete)
    monkeypatch.setattr(pipeline, "intake_embeddings", embeddings)
    monkeypatch.setattr(pipeline, "index_document_chunks", index)
    expected_error = asyncio.CancelledError if cancelled else RuntimeError
    with pytest.raises(expected_error, match="injected second-cluster error") as raised:
        await heartbeat.run_once(digest_only=True, limit=3)

    run = db.get_latest_resumable_run()
    run_id = run["run_id"]
    assert run["status"] == ("interrupted" if cancelled else "failed")
    checkpoints = db.load_checkpoints(run_id)
    assert checkpoints["collect"]["raw_item_ids"] == [1, 2, 3]
    assert checkpoints["dedup"]["created"] == 3
    assert checkpoints["dedup"]["merged"] == 0
    frozen = checkpoints["triage"]["selected_cluster_ids"]
    assert frozen == [3, 2, 1]
    assert checkpoints["synthesize"]["completed_clusters"] == {"3": expected[2]}
    assert set(checkpoints) == {"collect", "dedup", "triage", "synthesize"}
    first = db.get_document_record(expected[2])
    assert (vault.vault_dir / first.vault_path).read_text() == first.body_markdown
    assert db.get_cluster_representative(3)["status"] == RawItemStatus.SYNTHESIZED
    assert db.get_stats()["documents_count"] == 1
    assert indexing_calls == ([] if cancelled else [[first.doc_id]])
    missing = db.list_unembedded_chunks(heartbeat.settings.embed_model)
    assert bool(missing) is (interruption != "synthesis")
    assert ("Partial vector indexing failed" in caplog.text) is (interruption == "embedding")
    assert f"Continue this run with xclaw resume {run_id}." in raised.value.__notes__

    # New arrivals and changed ranking settings cannot change the frozen L2 set.
    new_note = _insert(db, 4)
    heartbeat.settings.l2_max_items = 1
    heartbeat.settings.l1_min_score = 10
    resuming = True
    result = await heartbeat.resume(run_id)

    assert result.run_id == run_id
    assert result.stats.synthesized == 3
    assert [note.doc_id for note in result.notes] == expected[::-1]
    assert l2_calls == [
        "Agent runtime 3",
        "Agent runtime 2",
        "Agent runtime 2",
        "Agent runtime 1",
    ]
    assert calls == [run_id] * 7
    assert db.get_document_record(new_note) is None
    assert db.get_stats()["documents_count"] == 4
    assert not db.list_unembedded_chunks(heartbeat.settings.embed_model)
    assert len(list(vault.vault_dir.glob("notes/*/*.md"))) == 3
    assert list(vault.vault_dir.glob("digests/*.md")) == [
        vault.vault_dir / result.digest.vault_path
    ]
    digest_text = (vault.vault_dir / result.digest.vault_path).read_text()
    assert yaml.safe_load(digest_text.split("---", 2)[1])["note_ids"] == expected[::-1]
    checkpoints = db.load_checkpoints(run_id)
    assert checkpoints["triage"]["selected_cluster_ids"] == frozen
    assert checkpoints["digest"] == {
        "digest_doc_id": result.digest.doc_id,
        "path": result.digest.vault_path,
    }
    assert db.get_pipeline_run(run_id)["status"] == "completed"
    assert db.get_latest_resumable_run() is None


@pytest.mark.parametrize("interrupt", [False, True], ids=["failure", "cancellation"])
async def test_concurrent_synthesis_keeps_completed_checkpoints(heartbeat, monkeypatch, interrupt):
    from xclaw.llm.router import ModelRouter

    db = heartbeat.db
    heartbeat.settings.l2_concurrency = 2
    expected = [_insert(db, number) for number in range(1, 6)]
    now = datetime.now(UTC)
    with db.connect() as conn:
        selected = [db.assign_raw_cluster(conn, raw_id, None, now) for raw_id in range(1, 6)]
    for raw_id in range(1, 6):
        db.save_triage_result(raw_id, status=RawItemStatus.NEW, score=9, reason="Relevant")
    run_id = "concurrent-synthesis"
    db.record_pipeline_run(run_id, "digest", "running")
    started = {number: asyncio.Event() for number in range(1, 6)}
    fail = asyncio.Event()
    failure_raised = asyncio.Event()
    finish_fourth = asyncio.Event()
    cancelled = set()

    async def complete(self, messages, schema, *, tier, run_id, response_format):
        title = json.loads(messages[-1]["content"])["representative"]["title"]
        number = int(title.rsplit(" ", 1)[-1])
        started[number].set()
        if number == 1:
            await started[2].wait()
        try:
            if number == 2:
                await fail.wait()
                failure_raised.set()
                raise RuntimeError("concurrent cluster failed")
            if number == 4:
                await finish_fourth.wait()
        except asyncio.CancelledError:
            await asyncio.sleep(0)
            cancelled.add(number)
            raise
        return _note(schema, title)

    monkeypatch.setattr(ModelRouter, "complete_structured", complete)
    completed = {}
    saved = {str(selected[0]): expected[0], str(selected[2]): expected[2]}
    async with ModelRouter(heartbeat.settings, db) as router:
        task = asyncio.create_task(
            heartbeat._synthesize(run_id, selected, completed, router, now, None)
        )
        try:
            async with asyncio.timeout(5):
                await started[4].wait()
                assert all(started[number].is_set() for number in (1, 2, 3))
                assert not started[5].is_set()
                assert db.load_checkpoints(run_id)["synthesize"] == {"completed_clusters": saved}
                if interrupt:
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                else:
                    fail.set()
                    await failure_raised.wait()
                    assert not task.done()
                    finish_fourth.set()
                    with pytest.raises(RuntimeError, match="concurrent cluster failed"):
                        await task
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    if not interrupt:
        saved[str(selected[3])] = expected[3]
    assert cancelled == ({2, 4} if interrupt else set())
    assert not started[5].is_set()
    assert completed == saved
    assert db.load_checkpoints(run_id)["synthesize"] == {"completed_clusters": saved}
    assert [row["status"] for row in db.list_raw_items()] == [
        RawItemStatus.SYNTHESIZED if str(cluster_id) in saved else RawItemStatus.NEW
        for cluster_id in selected
    ]


async def test_resume_repairs_digest_publication_without_recollecting(
    heartbeat, monkeypatch
) -> None:
    from xclaw.llm.router import ModelRouter
    from xclaw.pipeline import heartbeat as pipeline

    collection_calls = []
    model_calls = []
    publish = heartbeat.vault.write_digest

    async def collect(sources, db, vault, registry, **options):
        collection_calls.append(options)
        _insert(db, 1)
        return [CollectionStats(source_id="rss", source_name="RSS", fetched=1, inserted=1)]

    async def complete(self, messages, schema, *, tier, **kwargs):
        model_calls.append(tier)
        if tier == "fast":
            return schema(relevance=9, novelty=9, reason="Relevant", tags=[])
        return _note(schema, "Agent runtime")

    def fail(_doc):
        raise OSError("injected digest vault failure")

    monkeypatch.setattr(pipeline, "run_collection", collect)
    monkeypatch.setattr(ModelRouter, "complete_structured", complete)
    monkeypatch.setattr(heartbeat.vault, "write_digest", fail)
    with pytest.raises(OSError, match="injected digest vault failure"):
        await heartbeat.run_once(limit=1)

    run = heartbeat.db.get_latest_resumable_run()
    assert run["status"] == "failed"
    saved = heartbeat.db.get_document_record(f"digest-{run['run_id']}")
    assert saved is not None
    assert not (heartbeat.vault.vault_dir / saved.vault_path).exists()
    assert "digest" not in heartbeat.db.load_checkpoints(run["run_id"])

    monkeypatch.setattr(heartbeat.vault, "write_digest", publish)
    result = await heartbeat.resume()
    assert result.digest == saved
    assert result.stats.fetched == result.stats.synthesized == 1
    assert (heartbeat.vault.vault_dir / saved.vault_path).read_text() == saved.body_markdown
    assert len(collection_calls) == 1
    assert model_calls == ["fast", "strong"]
    assert heartbeat.db.get_stats()["documents_count"] == 2
    assert heartbeat.db.get_stats()["pipeline_runs_count"] == 1


@pytest.mark.parametrize(
    ("needs_resume", "backlog"), [(False, False), (True, False), (False, True)],
)
async def test_heartbeat_embeds_note_and_digest_chunks(
    heartbeat, monkeypatch, needs_resume, backlog,
):
    from xclaw.llm.router import ModelRouter
    from xclaw.models import DocumentRecord
    from xclaw.pipeline import heartbeat as pipeline

    db = heartbeat.db
    model = heartbeat.settings.embed_model
    note_id = _insert(db, 1)
    index = pipeline.index_document_chunks
    embedding_batches = []
    if backlog:
        db.upsert_document_with_chunks(
            DocumentRecord(
                doc_id="prior", title="Prior note", source_type="rss",
                source_url="https://example.test", summary="Old", body_markdown="Old",
                vault_path="prior.md",
            ),
            ["First", "Second"],
        )

    class Embedder:
        async def embed(self, texts, *, run_id):
            embedding_batches.append(texts)
            return [[1.0, 0.0] for _ in texts]

    @asynccontextmanager
    async def embeddings(settings, db, *, has_items):
        yield Embedder() if has_items else None

    async def complete(self, messages, schema, *, tier, **kwargs):
        if tier == "fast":
            return schema(relevance=9, novelty=9, reason="Relevant", tags=[])
        return _note(schema, "Agent runtime")

    async def index_note_then_fail(db, embed, model, *, run_id, doc_ids):
        assert db.load_checkpoints(run_id)["digest"]["digest_doc_id"] == doc_ids[-1]
        assert doc_ids == [note_id, f"digest-{run_id}"]
        await index(db, embed, model, run_id=run_id, doc_ids=[note_id])
        raise RuntimeError("interrupted chunk indexing")

    monkeypatch.setattr(ModelRouter, "complete_structured", complete)
    monkeypatch.setattr(pipeline, "intake_embeddings", embeddings)
    if needs_resume:
        monkeypatch.setattr(pipeline, "index_document_chunks", index_note_then_fail)
        with pytest.raises(RuntimeError, match="interrupted chunk indexing"):
            await heartbeat.run_once()
        run_id = db.get_latest_resumable_run()["run_id"]
        missing = db.list_unembedded_chunks(model)
        assert {chunk["doc_id"] for chunk in missing} == {f"digest-{run_id}"}
        embedding_batches.clear()
    track_index = AsyncMock(wraps=index)
    monkeypatch.setattr(pipeline, "index_document_chunks", track_index)
    if needs_resume:
        result = await heartbeat.resume()
        assert sum(map(len, embedding_batches)) == len(missing)
    else:
        result = await heartbeat.run_once()

    assert [note.doc_id for note in result.notes] == [note_id]
    assert result.digest is not None
    expected = [[note_id, result.digest.doc_id]]
    if backlog:
        expected.append(["prior"])
    assert [call.kwargs["doc_ids"] for call in track_index.await_args_list] == expected
    stats = overview(db, model)
    assert stats["embedded_chunks"] == stats["searchable_chunks"] >= 2
    assert stats["vector_coverage"] == 1.0


@pytest.mark.parametrize("needs_resume", [False, True])
async def test_heartbeat_surfaces_checkpointed_source_errors(heartbeat, monkeypatch, needs_resume):
    from xclaw.pipeline import heartbeat as pipeline

    reason = "HTTP 429 " + "x" * 250
    collect_calls = []

    async def collect(*args, **kwargs):
        collect_calls.append(True)
        return [
            CollectionStats(source_id="rss", source_name="Local RSS", error=reason),
            CollectionStats(source_id="other", source_name="Other RSS", error=""),
        ]

    async def fail_dedup(*args, **kwargs):
        raise RuntimeError("interrupted after collection")

    monkeypatch.setattr(pipeline, "run_collection", collect)
    if needs_resume:
        with monkeypatch.context() as patch:
            patch.setattr(heartbeat, "_dedup", fail_dedup)
            with pytest.raises(RuntimeError, match="interrupted after collection"):
                await heartbeat.run_once()
        result = await heartbeat.resume()
    else:
        result = await heartbeat.run_once()

    assert len(collect_calls) == 1
    assert result.notes == []
    assert result.source_errors == [
        {"source_id": "rss", "name": "Local RSS", "error": reason[:240]}
    ]


async def test_heartbeat_lock_contention(heartbeat) -> None:
    from xclaw.pipeline.heartbeat import HeartbeatBusy

    lock_path = heartbeat.settings.data_dir / ".heartbeat.lock"
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(HeartbeatBusy, match="owns the heartbeat lock"):
            await heartbeat.run_once()
        with pytest.raises(HeartbeatBusy):
            await heartbeat.resume()
        assert heartbeat.db.get_stats()["pipeline_runs_count"] == 0

    result = await heartbeat.run_once()
    assert heartbeat.db.get_pipeline_run(result.run_id)["status"] == "completed"


async def test_scheduler_can_release_lock_between_runs(heartbeat, monkeypatch) -> None:
    from xclaw.pipeline.heartbeat import HeartbeatBusy

    running, release, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def start(limit, *, digest_only):
        calls.append(limit)
        if limit is None:
            running.set()
            await release.wait()

    monkeypatch.setattr(heartbeat, "_start", start)
    scheduled = asyncio.create_task(
        heartbeat.run_forever(
            handle_signals=False, lock_between_runs=False, on_result=lambda result: delivered.set()
        )
    )
    try:
        async with asyncio.timeout(2):
            await running.wait()
            with pytest.raises(HeartbeatBusy):
                await heartbeat.run_once(limit=10, handle_signals=False)
            release.set()
            await delivered.wait()
            await heartbeat.run_once(limit=10, handle_signals=False)
        assert calls == [None, 10]
    finally:
        scheduled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await scheduled


async def test_scheduler_resumes_after_synthesis_timeout(heartbeat, monkeypatch, caplog) -> None:
    from openai import APITimeoutError

    from xclaw.llm.router import ModelRouter
    from xclaw.pipeline import heartbeat as pipeline

    heartbeat.settings.l2_concurrency = 1
    db = heartbeat.db
    expected = [_insert(db, number) for number in range(1, 3)]
    collection_calls = []
    synthesis_calls = []
    sleeps = []
    delivered = []

    async def collect(*args, **kwargs):
        collection_calls.append(True)
        return []

    async def complete(self, messages, schema, *, tier, run_id, **kwargs):
        if tier == "fast":
            return schema(relevance=8, novelty=8, reason="Relevant", tags=[])
        title = json.loads(messages[-1]["content"])["representative"]["title"]
        synthesis_calls.append((run_id, title))
        if len(synthesis_calls) == 2:
            raise APITimeoutError(request=httpx.Request("POST", "https://example.test"))
        return _note(schema, title)

    async def sleep(seconds):
        sleeps.append(seconds)
        with heartbeat._lock():
            if len(sleeps) == 1:
                run = db.get_latest_resumable_run()
                assert run["status"] == "failed"
                assert run["error"] == "APITimeoutError"
                checkpoints = db.load_checkpoints(run["run_id"])
                assert checkpoints["synthesize"]["completed_clusters"] == {"2": expected[1]}
                assert delivered == []
                return
        raise asyncio.CancelledError

    async def deliver(result):
        delivered.append(result)

    monkeypatch.setattr(pipeline, "run_collection", collect)
    monkeypatch.setattr(ModelRouter, "complete_structured", complete)
    monkeypatch.setattr(pipeline.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await heartbeat.run_forever(
            interval_minutes=30, on_result=deliver, handle_signals=False, lock_between_runs=False,
        )

    [result] = delivered
    assert sleeps == [900, 1800]
    assert len(collection_calls) == 1
    assert synthesis_calls == [
        (result.run_id, "Agent runtime 2"),
        (result.run_id, "Agent runtime 1"),
        (result.run_id, "Agent runtime 1"),
    ]
    assert [note.doc_id for note in result.notes] == expected[::-1]
    assert db.get_pipeline_run(result.run_id)["status"] == "completed"
    assert db.get_stats()["pipeline_runs_count"] == 1
    assert f"Heartbeat cycle failed (attempt 1, next_resume={result.run_id})" in caplog.text


async def test_scheduler_starts_fresh_after_two_failed_resumes(heartbeat, monkeypatch) -> None:
    from xclaw.pipeline import heartbeat as pipeline

    dedup = heartbeat._dedup
    dedup_ids = []
    sleeps = []
    delivered = []

    async def collect(*args, **kwargs):
        return []

    async def fail_dedup(run_id, *args):
        dedup_ids.append(run_id)
        if len(dedup_ids) <= 3:
            raise RuntimeError("transient dedup failure")
        return await dedup(run_id, *args)

    async def sleep(seconds):
        sleeps.append(seconds)
        if delivered:
            raise asyncio.CancelledError
        assert len(sleeps) <= 3

    monkeypatch.setattr(pipeline, "run_collection", collect)
    monkeypatch.setattr(heartbeat, "_dedup", fail_dedup)
    monkeypatch.setattr(pipeline.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await heartbeat.run_forever(
            interval_minutes=40, on_result=delivered.append, handle_signals=False,
        )

    [result] = delivered
    failed_run_id = dedup_ids[0]
    assert sleeps == [900, 1800, 2400, 2400]
    assert dedup_ids == [failed_run_id] * 3 + [result.run_id]
    assert failed_run_id != result.run_id
    assert heartbeat.db.get_pipeline_run(failed_run_id)["status"] == "failed"
    assert heartbeat.db.get_pipeline_run(result.run_id)["status"] == "completed"


async def test_scheduler_starts_fresh_after_external_resume(heartbeat, monkeypatch) -> None:
    from xclaw.pipeline import heartbeat as pipeline

    collect = heartbeat._collect
    collected_ids = []
    resumed_ids = []
    delivered = []
    sleeps = []

    async def fail_first_collection(run_id, *args):
        collected_ids.append(run_id)
        if len(collected_ids) == 1:
            raise RuntimeError("transient collection failure")
        return await collect(run_id, *args)

    async def run_collection(*args, **kwargs):
        return []

    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 1:
            result = await heartbeat.resume(collected_ids[0])
            resumed_ids.append(result.run_id)
            return
        raise asyncio.CancelledError

    monkeypatch.setattr(pipeline, "run_collection", run_collection)
    monkeypatch.setattr(heartbeat, "_collect", fail_first_collection)
    monkeypatch.setattr(pipeline.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await heartbeat.run_forever(
            interval_minutes=5, on_result=delivered.append, handle_signals=False,
            lock_between_runs=False,
        )

    [result] = delivered
    [externally_completed_id] = resumed_ids
    assert sleeps == [300, 300]
    assert collected_ids == [externally_completed_id, externally_completed_id, result.run_id]
    assert result.run_id != externally_completed_id
    assert heartbeat.db.get_pipeline_run(externally_completed_id)["status"] == "completed"


async def test_scheduler_waits_full_interval_after_callback_failure(
    heartbeat, monkeypatch, caplog
) -> None:
    from xclaw.pipeline import heartbeat as pipeline

    events = []

    async def collect(*args, **kwargs):
        events.append("collect")
        return []

    def deliver(result):
        events.append(result.run_id)
        if len(events) == 2:
            raise RuntimeError("transient delivery failure")

    async def sleep(seconds):
        events.append(seconds)
        if len(events) > 3:
            raise asyncio.CancelledError

    monkeypatch.setattr(pipeline, "run_collection", collect)
    monkeypatch.setattr(pipeline.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await heartbeat.run_forever(interval_minutes=30, on_result=deliver, handle_signals=False)

    first_run_id, second_run_id = events[1], events[4]
    assert events == ["collect", first_run_id, 1800, "collect", second_run_id, 1800]
    assert first_run_id != second_run_id
    assert heartbeat.db.get_pipeline_run(first_run_id)["status"] == "completed"
    assert f"Heartbeat result callback failed for run {first_run_id}" in caplog.text


@pytest.mark.parametrize("error_kind", ["lock", "cycle", "callback-busy", "callback-interrupted"])
async def test_scheduler_propagates_busy_and_interrupted(
    heartbeat, monkeypatch, error_kind
) -> None:
    from xclaw.pipeline import heartbeat as pipeline

    async def sleep(seconds):
        pytest.fail("Heartbeat should propagate the error before sleeping")

    monkeypatch.setattr(pipeline.asyncio, "sleep", sleep)
    if error_kind == "lock":
        with heartbeat._lock(), pytest.raises(pipeline.HeartbeatBusy):
            await heartbeat.run_forever(handle_signals=False, lock_between_runs=False)
        return

    error = (
        pipeline.HeartbeatBusy("offline busy") if error_kind == "callback-busy"
        else pipeline.HeartbeatInterrupted(signal.SIGTERM)
    )

    async def start(*args, **kwargs):
        if error_kind == "cycle":
            raise error

    async def deliver(result):
        raise error

    monkeypatch.setattr(heartbeat, "_start", start)
    with pytest.raises(type(error)) as caught:
        await heartbeat.run_forever(
            on_result=deliver, handle_signals=False, lock_between_runs=False,
        )
    assert caught.value is error


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
async def test_heartbeat_signal_preserves_partial_triage(heartbeat, monkeypatch, signum) -> None:
    from xclaw.llm.router import ModelRouter
    from xclaw.pipeline.heartbeat import HeartbeatInterrupted

    _insert(heartbeat.db, 1)
    _insert(heartbeat.db, 2)
    interrupt = True
    calls = []

    async def complete(self, messages, schema, *, tier, **kwargs):
        title = json.loads(messages[-1]["content"])["title"]
        calls.append((tier, title))
        if title.endswith("2") and interrupt:
            signal.raise_signal(signum)
            await asyncio.Future()
        return schema(relevance=1, novelty=1, reason="Filtered", tags=[])

    monkeypatch.setattr(ModelRouter, "complete_structured", complete)
    previous_handler = signal.getsignal(signum)
    with pytest.raises(HeartbeatInterrupted) as stop:
        await heartbeat.run_once(digest_only=True)

    assert stop.value.signum == signum
    assert signal.getsignal(signum) == previous_handler
    run = heartbeat.db.get_latest_resumable_run()
    assert run["status"] == "interrupted"
    assert heartbeat.db.load_checkpoints(run["run_id"])["triage"] == {"pending_item_ids": [1, 2]}
    assert [row["status"] for row in heartbeat.db.list_raw_items()] == ["filtered", "new"]

    interrupt = False
    result = await heartbeat.resume()
    assert result.stats.filtered == 2
    assert result.digest is None
    assert calls == [
        ("fast", "Agent runtime 1"),
        ("fast", "Agent runtime 2"),
        ("fast", "Agent runtime 2"),
    ]
    assert heartbeat.db.load_checkpoints(run["run_id"])["synthesize"] == {"completed_clusters": {}}


async def test_heartbeat_loop_stops_while_waiting(heartbeat) -> None:
    from xclaw.pipeline.heartbeat import HeartbeatInterrupted

    results = []

    def report(result):
        results.append(result)
        asyncio.get_running_loop().call_soon(signal.raise_signal, signal.SIGTERM)

    with pytest.raises(HeartbeatInterrupted, match="SIGTERM"):
        await asyncio.wait_for(
            heartbeat.run_forever(interval_minutes=2, on_result=report), timeout=2
        )
    assert len(results) == 1
    assert heartbeat.db.get_pipeline_run(results[0].run_id)["status"] == "completed"
    assert heartbeat.db.get_latest_resumable_run() is None


async def test_resume_recovers_running_row_after_digest_checkpoint(heartbeat, monkeypatch) -> None:
    db = heartbeat.db
    record = db.record_pipeline_run

    def crash(run_id, pipeline_type, status, **options):
        if status == "completed":
            raise SystemExit("interrupted before final run status")
        record(run_id, pipeline_type, status, **options)

    monkeypatch.setattr(db, "record_pipeline_run", crash)
    with pytest.raises(SystemExit, match="before final run status"):
        await heartbeat.run_once(digest_only=True)

    run = db.get_latest_resumable_run()
    assert run["status"] == "running"
    assert db.load_checkpoints(run["run_id"])["digest"] == {"digest_doc_id": None, "path": None}

    def do_not_publish(*args):
        pytest.fail("The digest checkpoint should skip publishing.")

    monkeypatch.setattr(heartbeat, "_publish_digest", do_not_publish)
    monkeypatch.setattr(db, "record_pipeline_run", record)
    result = await heartbeat.resume()
    assert result.run_id == run["run_id"]
    assert result.digest is None
    assert db.get_pipeline_run(result.run_id)["status"] == "completed"


async def test_dedup_checkpoint_commits_with_cluster_changes(heartbeat, monkeypatch) -> None:
    db = heartbeat.db
    _insert(db, 1)
    save = db.save_checkpoint

    def fail_dedup(run_id, step_name, state, **kwargs):
        if step_name == "dedup":
            raise OSError("checkpoint write failed")
        save(run_id, step_name, state, **kwargs)

    monkeypatch.setattr(db, "save_checkpoint", fail_dedup)
    with pytest.raises(OSError, match="checkpoint write failed"):
        await heartbeat.run_once(digest_only=True)

    run = db.get_latest_resumable_run()
    assert db.list_raw_items()[0]["cluster_id"] is None
    assert set(db.load_checkpoints(run["run_id"])) == {"collect"}


@pytest.mark.parametrize("failure", [None, "lookup", "provider", "index", "unconfigured"])
async def test_heartbeat_backfills_residual_vectors_on_empty_run(
    heartbeat, monkeypatch, caplog, failure,
):
    from xclaw.models import DocumentRecord, DocumentTier
    from xclaw.pipeline import heartbeat as pipeline

    db = heartbeat.db
    model = heartbeat.settings.embed_model
    for doc_id, tier in [("inbox", DocumentTier.INBOX), ("b", "note"), ("a", "note")]:
        db.upsert_document_with_chunks(
            DocumentRecord(
                doc_id=doc_id, doc_tier=tier, title=doc_id, source_type="rss",
                source_url="https://example.test", summary="Text", body_markdown="Text",
                vault_path=f"{doc_id}.md",
            ),
            ["First", "Second"],
        )

    lookups, providers, calls = [], [], []
    lookup = db.list_unembedded_chunks
    index = pipeline.index_document_chunks

    def missing(model, **kwargs):
        if "doc_ids" not in kwargs:
            lookups.append((model, kwargs))
            if failure == "lookup":
                raise RuntimeError("lookup failed")
        return lookup(model, **kwargs)

    class Embedder:
        async def embed(self, texts, *, run_id):
            db.record_trace(
                run_id=run_id, span_name="llm.embed", model=model, prompt_tokens=42,
                latency_ms=1, metadata={},
            )
            if failure == "index":
                raise RuntimeError("embedding failed")
            return [[1.0, 0.0] for _ in texts]

    @asynccontextmanager
    async def embeddings(settings, db, *, has_items):
        if has_items:
            providers.append(True)
            if failure == "provider":
                raise RuntimeError("provider failed")
        yield Embedder() if has_items and failure != "unconfigured" else None

    async def record_index(db, embed, model, *, run_id, doc_ids):
        calls.append((model, run_id, doc_ids))
        return await index(db, embed, model, run_id=run_id, doc_ids=doc_ids)

    monkeypatch.setattr(db, "list_unembedded_chunks", missing)
    monkeypatch.setattr(pipeline, "intake_embeddings", embeddings)
    monkeypatch.setattr(pipeline, "index_document_chunks", record_index)
    result = await heartbeat.run_once()
    assert not result.notes and result.digest is None
    run = db.get_pipeline_run(result.run_id)
    assert run["status"] == "completed"
    assert lookups == [(model, {"include_inbox": False, "limit": 256})]
    assert len(providers) == int(failure != "lookup")
    if failure in (None, "index"):
        assert calls == [(model, result.run_id, ["b", "a"])]
        assert result.stats.prompt_tokens == json.loads(run["stats_json"])["prompt_tokens"] == 42
    else:
        assert calls == []
    assert ("backfill failed" in caplog.text) == (failure in ("lookup", "provider", "index"))
    if failure is None:
        assert {r["doc_id"] for r in lookup(model, include_inbox=True)} == {"inbox"}
        await heartbeat.run_once()
        assert len(providers) == len(calls) == 1
        assert len(lookups) == 2

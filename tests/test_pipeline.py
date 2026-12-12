"""Regression coverage for the first two intelligence-funnel stages."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from xclaw.config import Settings
from xclaw.llm.embeddings import EMBEDDING_BATCH_SIZE, OpenAIEmbeddingProvider
from xclaw.models import RawItem, SourceConfig, SourceType
from xclaw.pipeline.dedup import run_dedup
from xclaw.pipeline.triage import run_triage
from xclaw.storage.db import Database


def raw_item(db: Database, title: str, source_type: SourceType = SourceType.RSS) -> int:
    db.upsert_source(SourceConfig(id=source_type.value, name=source_type.value, type=source_type))
    item_id, inserted = db.insert_raw_item(
        RawItem(
            source_id=source_type.value,
            source_type=source_type,
            external_id=title,
            url=f"https://example.test/{title.replace(' ', '-')}",
            title=title,
            summary="Test summary",
            content="Test body",
        )
    )
    assert inserted and item_id is not None
    return item_id


class ExampleEmbedding:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def embed(self, texts, *, run_id):
        self.calls.append(texts)
        return [[0.0, 1.0] if item.startswith("Weather") else [1.0, 0.01] for item in texts]


async def test_l0_merges_prioritized_and_cached_items_across_days(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    db.init_schema()
    report = raw_item(db, "Agent release report")
    paper = raw_item(db, "Agent research release", SourceType.ARXIV)
    weather = raw_item(db, "Weather forecast")
    provider = ExampleEmbedding()
    day = datetime(2026, 12, 2, tzinfo=UTC)
    first = await run_dedup(db, provider, model="test", run_id="first", now=day)
    assert (first.semantic_dedup, first.created, first.merged) == (True, 2, 1)
    rows = {item["id"]: item for item in db.list_raw_items()}
    agents = rows[paper]["cluster_id"]
    assert rows[report]["status"] == "deduped"
    assert rows[report]["cluster_id"] == agents != rows[weather]["cluster_id"]

    new_report = raw_item(db, "Rewritten announcement")
    # A prior interrupted pass paid for this vector but had not assigned the item.
    db.save_raw_embeddings("test", {new_report: [1.0, 0.001]})
    second = await run_dedup(
        db,
        provider,
        model="test",
        run_id="second",
        raw_item_ids=[new_report],
        now=day + timedelta(days=1),
    )
    assert len(provider.calls) == 1
    assert (second.created, second.merged, second.cluster_ids) == (0, 1, [agents])

    expired = raw_item(db, "Agent research follow-up")
    third = await run_dedup(
        db,
        provider,
        model="test",
        run_id="third",
        raw_item_ids=[expired],
        now=day + timedelta(days=8),
    )
    assert third.created == 1
    with db.connect() as conn:
        cluster = conn.execute("SELECT * FROM clusters WHERE id = ?", (agents,)).fetchone()
    assert cluster["representative_item_id"] == paper
    assert cluster["item_count"] == 3


async def test_l0_promotes_higher_priority_pending_representative(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    db.init_schema()
    report = raw_item(db, "Blog preview")
    provider = ExampleEmbedding()
    first = await run_dedup(db, provider, model="test", run_id="first")
    paper = raw_item(db, "Paper", SourceType.ARXIV)
    second = await run_dedup(db, provider, model="test", run_id="second")
    assert second.cluster_ids == first.cluster_ids
    assert db.list_raw_items(item_ids=[report])[0]["status"] == "deduped"
    assert db.list_triage_representatives(second.cluster_ids)[0]["id"] == paper


async def test_embedding_provider_batches_restores_order_and_records_trace(tmp_path: Path) -> None:
    db = Database(tmp_path / "db.sqlite")
    db.init_schema()
    posted = []

    async def create(**options):
        posted.append(options)
        batch = options["input"]
        return SimpleNamespace(
            data=[
                SimpleNamespace(index=i, embedding=[float(text), 1.0])
                for i, text in reversed(list(enumerate(batch)))
            ],
            usage=SimpleNamespace(prompt_tokens=len(batch)),
        )

    client = SimpleNamespace(embeddings=SimpleNamespace(create=create))
    provider = OpenAIEmbeddingProvider(client, db, "test-model")
    count = EMBEDDING_BATCH_SIZE + 2
    vectors = await provider.embed([str(i) for i in range(count)], run_id="embedding")
    assert vectors == [[float(i), 1.0] for i in range(count)]
    assert [len(request["input"]) for request in posted] == [EMBEDDING_BATCH_SIZE, 2]
    assert {request["model"] for request in posted} == {"test-model"}
    with db.connect() as conn:
        traces = conn.execute("SELECT * FROM traces WHERE run_id = 'embedding'").fetchall()
    assert all(row["span_name"] == "llm.embed" and row["status"] == "ok" for row in traces)
    assert sum(row["prompt_tokens"] for row in traces) == count


@pytest.mark.parametrize("override", [None, "Focus on runtime overrides."])
async def test_l1_filters_selects_and_isolates_invalid_outputs(
    tmp_path: Path, override: str | None
) -> None:
    pytest.importorskip("openai")
    db = Database(tmp_path / "db.sqlite")
    db.init_schema()
    for title in ("Useful AI agent", "Another agent", "Noise", "Malformed"):
        raw_item(db, title)
    profile = tmp_path / "profile.md"
    profile.write_text("Prefer practical AI agent techniques.")
    if override:
        db.set_app_setting("profile_override", override)
    settings = Settings(profile_path=profile, l2_max_items=1)
    dedup = await run_dedup(db, None, model="test", run_id="l1")
    assert (dedup.semantic_dedup, dedup.created, dedup.merged) == (False, 4, 0)
    calls = []

    class MockRouter:
        async def complete_structured(self, messages, schema, **options):
            assert (override or "Prefer practical AI agent techniques.") in messages[0]["content"]
            if override:
                assert "Prefer practical AI agent techniques." not in messages[0]["content"]
            assert options == {
                "tier": "fast",
                "response_format": {"type": "json_object"},
                "run_id": "l1",
            }
            title = json.loads(messages[1]["content"])["title"]
            calls.append(title)
            scores = {"Useful AI agent": 9, "Another agent": 8, "Noise": 1, "Malformed": "5"}
            return schema(relevance=scores[title], novelty=5, reason="test reason", tags=["agent"])

    result = await run_triage(
        db, MockRouter(), settings, cluster_ids=dedup.cluster_ids, run_id="l1"
    )
    rows = {row["title"]: row for row in result.items}
    assert result.selected_cluster_ids == [rows["Useful AI agent"]["cluster_id"]]
    assert rows["Useful AI agent"]["l1_score"] == 7.4
    assert json.loads(rows["Useful AI agent"]["l1_tags_json"]) == ["agent"]
    assert rows["Another agent"]["status"] == "new"
    assert rows["Noise"]["status"] == "filtered"
    assert rows["Malformed"]["status"] == "failed"
    resumed = await run_triage(
        db, MockRouter(), settings, cluster_ids=dedup.cluster_ids, run_id="l1"
    )
    assert resumed.selected_cluster_ids == result.selected_cluster_ids
    assert len(calls) == 5
    assert calls.count("Malformed") == 2


@pytest.mark.parametrize("failure", ["ValidationError", "StructuredOutputError", "APIError"])
@pytest.mark.parametrize("recover", [True, False])
async def test_l1_retries_only_schema_errors_once(tmp_path, failure, recover):
    openai = pytest.importorskip("openai")
    import httpx

    from xclaw.llm.router import StructuredOutputError

    db = Database(tmp_path / "db.sqlite")
    db.init_schema()
    raw_item(db, "Schema drift")
    settings = Settings(_env_file=None, profile_path=tmp_path / "profile.md", l1_min_score=6)
    dedup = await run_dedup(db, None, model="test", run_id="retry")
    calls = []

    async def complete(messages, schema, **options):
        calls.append(options["run_id"])
        if recover and len(calls) == 2:
            return schema(relevance=9, novelty=9, reason="Recovered", tags=["agent"])
        if failure == "APIError":
            request = httpx.Request("POST", "https://example.test")
            raise openai.APIError("offline", request, body=None)
        if failure == "StructuredOutputError":
            raise StructuredOutputError("Empty response")
        return schema(relevance="9", novelty=9, reason="Invalid", tags=[])

    result = await run_triage(
        db, SimpleNamespace(complete_structured=complete), settings,
        cluster_ids=dedup.cluster_ids, run_id="retry",
    )
    [row] = result.items
    assert calls == ["retry"] * (1 if failure == "APIError" else 2)
    if recover and failure != "APIError":
        assert result.failed == 0 and result.selected_cluster_ids == dedup.cluster_ids
        assert (row["status"], row["l1_score"], row["l1_reason"]) == ("new", 9, "Recovered")
    else:
        assert result.failed == 1 and not result.selected_cluster_ids
        assert (row["status"], row["l1_score"], row["l1_reason"]) == ("failed", None, failure)


@pytest.mark.parametrize("concurrency", [1, 3])
async def test_l1_limits_concurrent_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, concurrency: int
) -> None:
    pytest.importorskip("openai")
    db = Database(tmp_path / "db.sqlite")
    db.init_schema()
    for index in range(5):
        raw_item(db, f"Agent item {index}")
    dedup = await run_dedup(db, None, model="test", run_id="l1")
    monkeypatch.setenv("XCLAW_L1_CONCURRENCY", str(concurrency))
    settings = Settings(_env_file=None, profile_path=tmp_path / "profile.md", l2_max_items=5)
    active = peak = 0

    class MockRouter:
        async def complete_structured(self, messages, schema, **options):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0)
            active -= 1
            return schema(relevance=10, novelty=10, reason="Relevant", tags=[])

    result = await run_triage(
        db, MockRouter(), settings, cluster_ids=dedup.cluster_ids, run_id="l1"
    )
    assert peak == concurrency
    assert len(result.selected_cluster_ids) == 5


async def test_preview_preserves_original_database(tmp_path: Path, monkeypatch) -> None:
    pytest.importorskip("openai")
    from xclaw.pipeline import preview

    settings = Settings(data_dir=tmp_path, l1_api_key="test", embed_api_key="")
    db = Database(settings.db_path)
    db.init_schema()
    item_id = raw_item(db, "Test article")
    profile = tmp_path / "profile.md"
    profile.write_text("Test profile")
    settings.profile_path = profile

    async def score(self, messages, schema, **options):
        self._db.record_trace(
            run_id=options["run_id"],
            span_name="llm.complete",
            model="test",
            latency_ms=1,
            prompt_tokens=10,
            completion_tokens=5,
            metadata={"tier": "fast"},
        )
        return schema(relevance=10, novelty=10, reason="test", tags=[])

    monkeypatch.setattr(preview.ModelRouter, "complete_structured", score)
    result = await preview.preview_funnel(settings)
    assert result.triage.selected_cluster_ids
    assert (result.prompt_tokens, result.completion_tokens) == (10, 5)
    original = db.list_raw_items(item_ids=[item_id])[0]
    assert original["cluster_id"] is None and original["l1_score"] is None
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM traces").fetchone()[0] == 0


@pytest.mark.parametrize("profile_text", [None, " \n\t"])
async def test_l1_uses_default_profile_for_missing_or_blank_file(
    tmp_path: Path, profile_text: str | None
) -> None:
    pytest.importorskip("openai")
    from xclaw.pipeline.triage import DEFAULT_PROFILE

    db = Database(tmp_path / "db.sqlite")
    db.init_schema()
    raw_item(db, "Agent item")
    profile = tmp_path / "custom-profile.md"
    if profile_text is not None:
        profile.write_text(profile_text, encoding="utf-8")
    settings = Settings(profile_path=profile)
    dedup = await run_dedup(db, None, model="test", run_id="profile")

    class MockRouter:
        async def complete_structured(self, messages, schema, **options):
            assert DEFAULT_PROFILE in messages[0]["content"]
            return schema(relevance=8, novelty=8, reason="Relevant", tags=["智能体", "检索"])

    result = await run_triage(
        db, MockRouter(), settings, cluster_ids=dedup.cluster_ids, run_id="profile"
    )
    assert result.selected_cluster_ids == dedup.cluster_ids
    assert result.items[0]["l1_tags_json"] == '["智能体", "检索"]'


async def test_l2_backlog_does_not_consume_new_item_limit(tmp_path: Path, monkeypatch) -> None:
    pytest.importorskip("openai")
    from xclaw.models import RawItemStatus
    from xclaw.pipeline import preview

    settings = Settings(
        data_dir=tmp_path,
        l1_api_key="test",
        embed_api_key="",
        profile_path=tmp_path / "missing-profile.md",
        l2_max_items=2,
    )
    db = Database(settings.db_path)
    db.init_schema()
    expired, legacy_expired, older, newer = [
        raw_item(db, title)
        for title in ("Expired", "Legacy expired", "Older queued", "Newer queued")
    ]
    await run_dedup(db, None, model="test", run_id="backlog")
    for item_id in (expired, legacy_expired, older, newer):
        db.save_triage_result(
            item_id,
            status=RawItemStatus.NEW,
            score=10 if item_id <= legacy_expired else 8,
            reason="Previous score",
            relevance=8,
            novelty=8,
        )
    stale_time = (datetime.now(UTC) - timedelta(days=31)).isoformat()
    with db.connect() as conn:
        conn.execute("UPDATE raw_items SET l1_scored_at = ? WHERE id = ?", (stale_time, expired))
        conn.execute(
            "UPDATE raw_items SET l1_scored_at = NULL, fetched_at = ? WHERE id = ?",
            (stale_time, legacy_expired),
        )

    fresh = raw_item(db, "Fresh qualifying")
    second = raw_item(db, "Fresh noise")
    raw_item(db, "Beyond preview limit")
    scored = set()

    async def score(self, messages, schema, **options):
        title = json.loads(messages[1]["content"])["title"]
        scored.add(title)
        rating = 9 if title == "Fresh qualifying" else 1
        return schema(relevance=rating, novelty=rating, reason="New score", tags=[])

    monkeypatch.setattr(preview.ModelRouter, "complete_structured", score)
    result = await preview.preview_funnel(settings, limit=2)
    assert result.inputs == result.dedup.created == 2
    assert scored == {"Fresh qualifying", "Fresh noise"}
    items = {row["cluster_id"]: row for row in result.triage.items}
    assert [items[cluster_id]["id"] for cluster_id in result.triage.selected_cluster_ids] == [
        fresh,
        newer,
    ]
    assert {item["id"] for item in result.triage.items} == {fresh, second, newer}
    assert len(db.list_raw_items()) == 7
    assert db.list_raw_items(item_ids=[expired])[0]["l1_score"] == 10


def test_vector_cache_migration_preserves_each_model(tmp_path: Path) -> None:
    import struct

    db = Database(tmp_path / "db.sqlite")
    db.init_schema()
    item_id = raw_item(db, "Cache fixture")
    with db.connect() as conn:
        conn.execute("DROP TABLE raw_item_embeddings")
        conn.execute("""
            CREATE TABLE raw_item_embeddings (
                raw_item_id INTEGER PRIMARY KEY REFERENCES raw_items(id) ON DELETE CASCADE,
                model TEXT NOT NULL, dim INTEGER NOT NULL, vector_blob BLOB NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute(
            "INSERT INTO raw_item_embeddings VALUES (?, ?, ?, ?, ?)",
            (item_id, "legacy", 2, struct.pack("<2d", 0.25, 0.5), "2026-12-01T00:00:00+00:00"),
        )

    db.init_schema()
    db.init_schema()
    db.save_raw_embeddings("alternate", {item_id: [1.0, 0.0, 0.5]})
    assert db.get_raw_embeddings([item_id], "legacy") == {item_id: (0.25, 0.5)}
    assert db.get_raw_embeddings([item_id], "alternate") == {item_id: (1.0, 0.0, 0.5)}
    db.save_raw_embeddings("alternate", {item_id: [0.0, 1.0, 0.5]})
    assert db.get_raw_embeddings([item_id], "legacy") == {item_id: (0.25, 0.5)}
    with db.connect() as conn:
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        row = conn.execute(
            "SELECT created_at FROM raw_item_embeddings WHERE model = 'legacy'"
        ).fetchone()
        assert row["created_at"] == "2026-12-01T00:00:00+00:00"

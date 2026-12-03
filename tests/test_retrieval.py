"""Offline coverage for Stage 4 indexing, dense recall, and hybrid reranking."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from xclaw.config import Settings
from xclaw.llm.embeddings import EMBEDDING_BATCH_SIZE, OpenAIEmbeddingProvider
from xclaw.models import DocumentRecord, DocumentTier
from xclaw.storage import db as storage
from xclaw.storage.retrieval import HybridRetriever, index_document_chunks

NOW = datetime(2026, 1, 31, tzinfo=UTC)


@pytest.fixture
def db(tmp_path):
    database = storage.Database(tmp_path / "test.db")
    database.init_schema()
    return database


def add_document(db, name, chunks, *, published_at=NOW, tier=DocumentTier.NOTE):
    doc = DocumentRecord(
        doc_id=f"doc-{name}",
        doc_tier=tier,
        title=name,
        source_type="rss",
        source_url=f"https://example.com/{name}",
        summary="",
        body_markdown="\n".join(chunks),
        vault_path=f"{tier.value}/{name}.md",
        published_at=published_at,
        created_at=NOW,
    )
    db.upsert_document_with_chunks(doc, chunks)
    return doc


@pytest.mark.parametrize("distinct", [False, True])
def test_native_and_python_cosine_rankings(db, monkeypatch, distinct):
    pytest.importorskip("sqlite_vec")
    add_document(db, "first", ["one", "two"])
    add_document(db, "dense", ["three"])
    add_document(db, "negative", ["four"])
    add_document(db, "inbox", ["five"], tier=DocumentTier.INBOX)
    vectors = {
        ("doc-first", 0): [0.9, 0.2],
        ("doc-first", 1): [0.5, 0.5],
        ("doc-dense", 0): [0.3, 0.6],
        ("doc-negative", 0): [-1.0, 0.0],
        ("doc-inbox", 0): [1.0, 0.0],
    }
    pending = db.list_unembedded_chunks("test", include_inbox=True)
    db.save_chunk_embeddings(
        "test", {row["chunk_id"]: vectors[row["doc_id"], row["chunk_index"]] for row in pending}
    )
    db.save_chunk_embeddings("other", {pending[-1]["chunk_id"]: [1.0, 0.0]})
    native_loader = storage._load_sqlite_vec
    statements = []

    def load(conn):
        if not native_loader(conn):
            pytest.skip("This SQLite build cannot load sqlite-vec")
        assert conn.execute("SELECT vec_version()").fetchone()[0]
        conn.set_trace_callback(statements.append)
        return True

    monkeypatch.setattr(storage, "_load_sqlite_vec", load)
    query = [1.0, 0.0]
    native = db.search_vector(query, "test", distinct_documents=distinct)
    assert any("vec_distance_cosine" in sql for sql in statements)
    assert db.search_vector(query, "test", include_inbox=True)[0]["doc_id"] == "doc-inbox"
    assert db.search_vector(query, "test", doc_tier=DocumentTier.INBOX) == []
    assert db.search_vector(query, "other") == []
    assert db.search_vector([1, 0, 0], "test") == []
    monkeypatch.setattr(storage, "_load_sqlite_vec", lambda conn: False)
    fallback = db.search_vector(query, "test", distinct_documents=distinct)
    expected = ["doc-first"] + ([] if distinct else ["doc-first"]) + ["doc-dense", "doc-negative"]
    assert [hit["doc_id"] for hit in native] == expected
    assert [hit["chunk_id"] for hit in native] == [hit["chunk_id"] for hit in fallback]
    assert [hit["similarity"] for hit in native] == pytest.approx(
        [hit["similarity"] for hit in fallback], abs=1e-6
    )
    assert native[-1]["similarity"] == -1.0


def test_stage3_schema_upgrade_cascade_and_stale_embeddings(db):
    doc = add_document(db, "existing", ["old searchable content"])
    with db.connect() as conn:
        conn.executescript("""
            DROP TABLE chunk_embeddings;
            DROP INDEX idx_feedback_event_key;
            ALTER TABLE feedback_events DROP COLUMN event_key;
            INSERT INTO feedback_events (doc_id, channel, action, created_at)
            VALUES ('doc-existing', 'cli', 'like', '2026-01-01');
        """)
    db.init_schema()
    db.init_schema()
    assert db.get_feedback_scores([doc.doc_id]) == {doc.doc_id: 1}
    assert db.search_fts("searchable")[0]["doc_id"] == doc.doc_id

    [old] = db.list_unembedded_chunks("test")
    old_id = old["chunk_id"]
    assert db.save_chunk_embeddings("test", {old_id: [1, 0]}) == 1
    assert db.save_chunk_embeddings("test", {old_id: [0, 1]}) == 0
    assert db.save_chunk_embeddings("other", {old_id: [1, 0]}) == 1
    db.upsert_document_with_chunks(doc, ["replacement"])
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM chunk_embeddings").fetchone()[0] == 0
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert db.save_chunk_embeddings("test", {old_id: [1, 0]}) == 0
    [new] = db.list_unembedded_chunks("test")
    assert new["chunk_id"] > old_id
    assert db.search_fts("searchable") == []
    assert db.search_fts("replacement")[0]["chunk_id"] == new["chunk_id"]


class QueryProvider:
    async def embed(self, texts, *, run_id):
        assert texts == ["cursor"]
        return [[1.0, 0.0]]


async def test_rrf_fuses_document_matches_from_different_chunks(db):
    add_document(db, "keyword", ["cursor cursor cursor"])
    add_document(db, "both", ["cursor", "semantic replay"])
    add_document(db, "semantic", ["checkpoint replay"])
    pending = db.list_unembedded_chunks("test")
    db.save_chunk_embeddings(
        "test",
        {
            row["chunk_id"]: vector
            for row in pending
            if (
                vector := {
                    ("doc-both", 1): [0.9, 0.2],
                    ("doc-semantic", 0): [1.0, 0.0],
                }.get((row["doc_id"], row["chunk_index"]))
            )
            is not None
        },
    )
    settings = Settings(_env_file=None, embed_model="test", retrieval_time_decay_weight=0)
    retriever = HybridRetriever(db, settings)
    [both, *others] = await retriever.search("cursor", provider=QueryProvider())
    assert both.doc_id == "doc-both"
    assert (both.bm25_rank, both.vector_rank) == (2, 2)
    assert both.content == "cursor"
    assert both.score == pytest.approx(2 / (settings.rrf_k + 2))
    assert {hit.doc_id for hit in others} == {"doc-keyword", "doc-semantic"}
    bm25 = await retriever.search("cursor")
    assert [hit.doc_id for hit in bm25] == ["doc-keyword", "doc-both"]
    with pytest.raises(ValueError, match="XCLAW_EMBED_API_KEY"):
        await retriever.search("cursor", mode="vector")


async def test_recency_feedback_bounds_and_l1_examples(db):
    add_document(db, "a-old", ["cursor"], published_at=NOW - timedelta(days=30))
    add_document(db, "b-new", ["cursor"], published_at=NOW)
    settings = Settings(_env_file=None)
    retriever = HybridRetriever(db, settings)
    fresh, old = await retriever.search("cursor", now=NOW)
    assert (fresh.doc_id, fresh.time_decay) == ("doc-b-new", 1.0)
    assert (old.doc_id, old.time_decay) == ("doc-a-old", 0.5)
    assert old.score == pytest.approx(
        (1 - 0.5 * settings.retrieval_time_decay_weight) / (settings.rrf_k + old.bm25_rank)
    )

    for _ in range(20):
        db.record_feedback(doc_id=old.doc_id, action="like", channel="cli", note="useful")
        db.record_feedback(doc_id=fresh.doc_id, action="dislike", channel="cli", note="noise")
    db.record_feedback(doc_id=fresh.doc_id, action="bookmark", channel="cli")
    promoted, demoted = await retriever.search("cursor", now=NOW)
    assert (promoted.doc_id, promoted.feedback_net) == (old.doc_id, 20)
    assert (demoted.doc_id, demoted.feedback_net) == (fresh.doc_id, -20)
    assert 1 < promoted.score / old.score <= 1 + settings.retrieval_feedback_weight
    assert 1 - settings.retrieval_feedback_weight <= demoted.score / fresh.score < 1
    examples = db.recent_feedback_examples()
    assert examples == (
        [{"action": "dislike", "title": "b-new", "note": "noise"}] * 5
        + [{"action": "like", "title": "a-old", "note": "useful"}] * 5
    )


async def test_recency_preserves_old_exact_match_and_breaks_equal_similarity_tie(db):
    exact = add_document(db, "exact", ["checkpoint"], published_at=NOW - timedelta(days=90))
    older_tie = add_document(db, "a-older-tie", ["replay"], published_at=NOW - timedelta(days=30))
    fresher_tie = add_document(db, "b-fresher-tie", ["resume"])
    vectors = {exact.doc_id: [1.0, 0.0], older_tie.doc_id: [1.0, 0.2]}
    vectors[fresher_tie.doc_id] = vectors[older_tie.doc_id]
    for i in range(5):
        weaker = add_document(db, f"related-{i}", ["storage"])
        vectors[weaker.doc_id] = [1.0, 0.3 + 0.1 * i]
    db.save_chunk_embeddings(
        "test",
        {row["chunk_id"]: vectors[row["doc_id"]] for row in db.list_unembedded_chunks("test")},
    )

    retriever = HybridRetriever(db, Settings(_env_file=None, embed_model="test"))
    hits = await retriever.search("cursor", provider=QueryProvider(), now=NOW)

    assert all(hit.bm25_rank is None for hit in hits)
    by_doc = {hit.doc_id: hit for hit in hits}
    assert exact.doc_id in by_doc
    assert by_doc[exact.doc_id].vector_rank == 1
    assert by_doc[exact.doc_id].time_decay == pytest.approx(0.125)
    fresh, old = by_doc[fresher_tie.doc_id], by_doc[older_tie.doc_id]
    assert fresh.vector_similarity == pytest.approx(old.vector_similarity)
    assert old.vector_rank < fresh.vector_rank
    assert hits.index(fresh) < hits.index(old)


async def test_bm25_relaxes_literal_terms_and_keeps_strict_matches_first(db):
    strict = add_document(
        db, "strict", ["cursor checkpoint"], published_at=NOW - timedelta(days=90)
    )
    partial = add_document(db, "partial", ["cursor cursor", "cursor"])
    add_document(db, "inbox", ["cursor checkpoint"], tier=DocumentTier.INBOX)
    add_document(db, "unrelated", ["semantic replay"])
    retriever = HybridRetriever(db, Settings(_env_file=None))

    assert [row["doc_id"] for row in db.search_fts("cursor checkpoint")] == [strict.doc_id]
    hits = await retriever.search("cursor checkpoint", mode="bm25", limit=2, now=NOW)
    assert [(hit.doc_id, hit.bm25_rank) for hit in hits] == [
        (strict.doc_id, 1),
        (partial.doc_id, 2),
    ]
    hits = await retriever.search('cursor "absent-term" !!!', now=NOW)
    assert db.search_fts('cursor "absent-term" !!!') == []
    assert {hit.doc_id for hit in hits} == {strict.doc_id, partial.doc_id}


async def test_backfill_batches_traces_and_skips_existing_chunks(db):
    doc = add_document(db, "notes", [f"chunk {n}" for n in range(EMBEDDING_BATCH_SIZE + 2)])
    add_document(db, "inbox", ["raw"], tier=DocumentTier.INBOX)
    [first, *_] = db.list_unembedded_chunks("test")
    db.save_chunk_embeddings("test", {first["chunk_id"]: [1.0, 0.0]})
    batches = []

    async def create(*, input, model, encoding_format):
        assert model == "test" and encoding_format == "float"
        batches.append(input)
        return SimpleNamespace(
            data=[SimpleNamespace(index=i, embedding=[0.0, 1.0]) for i in range(len(input))],
            usage=SimpleNamespace(prompt_tokens=len(input)),
        )

    provider = OpenAIEmbeddingProvider(
        SimpleNamespace(embeddings=SimpleNamespace(create=create)), db, "test"
    )
    assert (
        await index_document_chunks(db, provider, "test", run_id="backfill", doc_ids=[doc.doc_id])
        == EMBEDDING_BATCH_SIZE + 1
    )
    assert await index_document_chunks(db, provider, "test", run_id="backfill") == 0
    assert (
        await index_document_chunks(db, provider, "test", run_id="backfill", include_inbox=True)
        == 1
    )
    assert [len(batch) for batch in batches] == [EMBEDDING_BATCH_SIZE, 1, 1]
    assert batches[0][0] == "notes\n\nchunk 1"
    with db.connect() as conn:
        traces = conn.execute(
            "SELECT span_name, status, prompt_tokens FROM traces "
            "WHERE run_id = 'backfill' ORDER BY id"
        ).fetchall()
        assert [tuple(row) for row in traces] == [
            ("llm.embed", "ok", EMBEDDING_BATCH_SIZE),
            ("llm.embed", "ok", 1),
            ("llm.embed", "ok", 1),
        ]
        assert (
            conn.execute("SELECT DISTINCT length(vector_blob) FROM chunk_embeddings").fetchone()[0]
            == 8
        )


async def test_interrupted_backfill_resumes_at_first_missing_chunk(db):
    add_document(db, "notes", [f"chunk {i}" for i in range(EMBEDDING_BATCH_SIZE + 1)])
    batches = []

    class Provider:
        async def embed(self, texts, *, run_id):
            batches.append(texts)
            if len(batches) == 2:
                raise RuntimeError("offline transport failure")
            return [[1.0, 0.0] for _ in texts]

    provider = Provider()
    with pytest.raises(RuntimeError, match="offline transport failure"):
        await index_document_chunks(db, provider, "test", run_id="interrupted")
    assert len(db.list_unembedded_chunks("test")) == 1
    assert await index_document_chunks(db, provider, "test", run_id="resume") == 1
    assert batches[1] == batches[2] == [f"notes\n\nchunk {EMBEDDING_BATCH_SIZE}"]

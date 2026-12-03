"""Offline end-to-end RAG flows using local SQLite and scripted model completions."""

import json
from collections import deque
from types import SimpleNamespace

import pytest

from xclaw.agent.rag import AgenticRAG, HopAssessment, QueryPlan, verify_citations
from xclaw.config import Settings
from xclaw.models import DocumentRecord
from xclaw.storage.db import Database
from xclaw.tools.knowledge import register_knowledge_tools
from xclaw.tools.registry import ToolRegistry


class ScriptedRouter:
    def __init__(self, *, plans=(), answers=()):
        self.plans = deque(plans)
        self.answers = deque(answers)
        self.requests = []

    async def complete_structured(self, messages, schema, *, tier, run_id, response_format):
        assert response_format == {"type": "json_object"}
        self.requests.append((schema, tier, run_id, messages))
        return schema.model_validate(self.plans.popleft())

    async def complete(self, messages, *, tier, run_id):
        self.requests.append(("complete", tier, run_id, messages))
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=self.answers.popleft()))]
        )


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "test.db")
    database.init_schema()
    return database


@pytest.fixture
def settings():
    return Settings(_env_file=None, l1_api_key="offline-fast", l2_api_key="offline-strong")


def note(db, name, title, chunk, body=None):
    doc_id = f"note-{name}"
    db.upsert_document_with_chunks(
        DocumentRecord(
            doc_id=doc_id,
            title=title,
            source_type="rss",
            source_url=f"https://example.com/{name}",
            summary=chunk,
            body_markdown=body or chunk,
            vault_path=f"notes/{name}.md",
        ),
        [chunk],
    )
    return doc_id


async def test_query_decomposition_follow_up_and_full_document_inspection(db, settings):
    first = note(db, "cursor", "Replay cursor", "cursor offsets", ("正文 " * 1500) + "tail marker")
    second = note(db, "snapshot", "Snapshots", "snapshots durability")
    third = note(db, "recovery", "Recovery", "transaction recovery")
    router = ScriptedRouter(
        plans=[
            {"sub_queries": ["cursor", "snapshots"], "needs_comparison": True},
            {
                "sufficient": False,
                "follow_up_queries": ["recovery", "cursor"],
                "inspect_doc_ids": [first, "note-invented"],
            },
        ],
        answers=[f"Use replay [{first}], snapshots [{second}] and recovery [{third}]."],
    )
    result = await AgenticRAG(db, router, settings).answer(
        "How does replay differ from snapshots?", mode="bm25", run_id="multi-hop"
    )
    assert result.hops_used == 2
    assert result.sub_queries == ["cursor", "snapshots", "recovery"]
    assert result.cited_doc_ids == [first, second, third]
    assert result.citation_precision == 1
    assert result.citation_warning is None
    assert {source["doc_id"] for source in result.sources} == {first, second, third}
    plan, assess, synthesis = router.requests
    assert [call[:3] for call in router.requests] == [
        (QueryPlan, "fast", "multi-hop"),
        (HopAssessment, "fast", "multi-hop"),
        ("complete", "strong", "multi-hop"),
    ]
    assert plan[3][-1]["content"] == result.question
    inspected = json.loads(assess[3][-1]["content"])["retrieved"]
    assert {entry["doc_id"] for entry in inspected} == {first, second}
    evidence = json.loads(synthesis[3][-1]["content"])["evidence"]
    assert {entry["doc_id"] for entry in evidence} == {first, second, third}
    assert next(entry for entry in evidence if entry["doc_id"] == first)["excerpt"].endswith(
        "tail marker"
    )


@pytest.mark.parametrize(
    ("draft", "repair", "precision", "unverified"),
    [
        ("Real [note-local] and [doc-fake].", "Real [note-local].", 1.0, []),
        ("Real [note-local] and [doc-fake].", "Still [note-local] [doc-bad].", 0.5, ["doc-bad"]),
        ("No citation.", "Now [note-local].", 1.0, []),
        ("No citation.", "", None, []),
    ],
)
async def test_citation_repair_is_one_shot(db, settings, draft, repair, precision, unverified):
    doc_id = note(db, "local", "cursor", "local evidence")
    router = ScriptedRouter(plans=[{"sub_queries": ["cursor"]}], answers=[draft, repair])
    result = await AgenticRAG(db, router, settings).answer("cursor?", max_hops=1)
    assert result.answer == (repair or draft)
    assert result.citation_precision == precision
    assert result.cited_doc_ids == ([doc_id] if repair else [])
    assert result.ungrounded_citations == unverified
    assert bool(result.citation_warning) == (bool(unverified) or not repair)
    assert len(router.requests) == 3
    repair_messages = router.requests[-1][3]
    assert repair_messages[-2] == {"role": "assistant", "content": draft}
    assert doc_id in repair_messages[-1]["content"]


def test_verify_citations_counts_unique_ids_and_reports_invented_ids():
    audit = verify_citations(
        "Valid [doc-actual] [doc-actual]. Unknown [doc-fake] [digest-missing].", {"doc-actual"}
    )
    assert audit.cited_doc_ids == ["doc-actual"]
    assert audit.ungrounded_citations == ["doc-fake", "digest-missing"]
    assert audit.citation_precision == pytest.approx(1 / 3)
    assert verify_citations("No citations", {"doc-actual"}).citation_precision is None


async def test_deep_dive_uses_document_body_and_related_note(db, settings):
    target = note(db, "target", "Replay cursor", "short excerpt", "Long body " * 900 + "tail")
    related = note(db, "related", "Replay cursor guide", "related note excerpt")
    router = ScriptedRouter(answers=[f"Mechanism [{target}] with background [{related}]."])
    result = await AgenticRAG(db, router, settings).deep_dive(target, run_id="deep-dive")
    assert result.cited_doc_ids == [target, related]
    assert result.citation_precision == 1
    assert result.retrieved_doc_ids == [target, related]
    assert [source["doc_id"] for source in result.sources] == [target, related]
    [(operation, tier, run_id, messages)] = router.requests
    assert (operation, tier, run_id) == ("complete", "strong", "deep-dive")
    payload = json.loads(messages[-1]["content"])
    assert payload["target_document"]["body_markdown"].endswith("tail")
    assert payload["related_notes"][0]["snippet"] == "related note excerpt"
    with pytest.raises(ValueError, match="not found"):
        await AgenticRAG(db, router, settings).deep_dive("note-missing")


async def test_empty_kb_does_not_call_model_and_missing_keys_are_clear(db):
    router = ScriptedRouter()
    settings = Settings(_env_file=None, l1_api_key=" ", l2_api_key="your_api_key_here")
    rag = AgenticRAG(db, router, settings)
    result = await rag.answer("Is there anything to read?")
    assert result.hops_used == 0
    assert result.retrieved_doc_ids == result.sources == []
    assert result.citation_warning is None
    assert not router.requests
    note(db, "available", "cursor", "local evidence")
    with pytest.raises(ValueError, match="XCLAW_L1_API_KEY or XCLAW_L2_API_KEY"):
        await rag.answer("cursor?")
    with pytest.raises(ValueError, match="XCLAW_EMBED_API_KEY"):
        await rag.answer("cursor?", mode="vector")


@pytest.mark.parametrize(("tier", "key"), [("fast", "l1_api_key"), ("strong", "l2_api_key")])
async def test_one_configured_model_handles_both_rag_tiers(db, tier, key):
    doc_id = note(db, "available", "cursor", "local evidence")
    settings = Settings(_env_file=None, **{key: "offline"})
    router = ScriptedRouter(
        plans=[{"sub_queries": ["cursor"]}],
        answers=[f"Evidence [{doc_id}]."],
    )
    result = await AgenticRAG(db, router, settings).answer("cursor?", max_hops=1)
    assert result.cited_doc_ids == [doc_id]
    assert [request[1] for request in router.requests] == [tier, tier]


async def test_feedback_tool_writes_l1_example_and_validates_arguments(db, settings, tmp_path):
    doc_id = note(db, "cursor", "Replay cursor", "cursor offsets")
    registry = ToolRegistry()
    register_knowledge_tools(registry, db, tmp_path / "sources.yaml", settings=settings)
    assert "record_feedback" in [schema["function"]["name"] for schema in registry.schemas()]
    response = await registry.call(
        "record_feedback", {"doc_id": doc_id, "action": "like", "note": "relevant"}
    )
    assert response["ok"] and response["result"]["event_id"] > 0
    assert db.get_feedback_scores([doc_id]) == {doc_id: 1}
    assert db.recent_feedback_examples() == [
        {"action": "like", "title": "Replay cursor", "note": "relevant"}
    ]
    invalid = await registry.call("record_feedback", {"doc_id": doc_id, "action": "delete"})
    assert not invalid["ok"]
    missing = await registry.call("record_feedback", {"doc_id": "note-missing", "action": "like"})
    assert not missing["ok"] and "Unknown document ID" in missing["error"]
    vector = await registry.call("search_knowledge", {"query": "cursor", "mode": "vector"})
    assert not vector["ok"] and "XCLAW_EMBED_API_KEY" in vector["error"]

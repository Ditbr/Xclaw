"""Local knowledge-base and source tools."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from xclaw.config import Settings, load_sources
from xclaw.llm.embeddings import EmbeddingProvider
from xclaw.storage.db import Database
from xclaw.storage.retrieval import EMBEDDING_REQUIRED, HybridRetriever, RetrievalMode
from xclaw.tools.registry import ToolError, ToolRegistry


class ToolArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchArguments(ToolArguments):
    query: Annotated[str, Field(min_length=1, max_length=500)]
    limit: Annotated[int, Field(ge=1, le=10)] = 5
    include_inbox: bool = False
    mode: RetrievalMode = "hybrid"


class DocumentArguments(ToolArguments):
    doc_id: Annotated[str, Field(min_length=1, max_length=128)]
    include_inbox: bool = False


class RecentArguments(ToolArguments):
    limit: Annotated[int, Field(ge=1, le=25)] = 5


class SourceArguments(ToolArguments):
    action: Literal["list", "enable", "disable", "reset"] = "list"
    source_id: Annotated[str, Field(min_length=1, max_length=128)] | None = None


class FeedbackArguments(ToolArguments):
    doc_id: Annotated[str, Field(min_length=1, max_length=128)]
    action: Literal["like", "dislike", "bookmark"]
    note: Annotated[str, Field(max_length=300)] = ""


def register_knowledge_tools(
    registry: ToolRegistry,
    db: Database,
    sources_path: Path,
    *,
    settings: Settings | None = None,
    provider: EmbeddingProvider | None = None,
) -> None:
    retriever = HybridRetriever(db, settings or Settings(_env_file=None))

    async def search(args: SearchArguments) -> list[dict]:
        if args.mode == "vector" and provider is None:
            raise ToolError(EMBEDDING_REQUIRED)
        hits = await retriever.search(
            args.query,
            mode=args.mode,
            limit=args.limit,
            include_inbox=args.include_inbox,
            distinct_documents=True,
            provider=provider,
        )
        return [
            {
                "doc_id": hit.doc_id,
                "title": hit.title,
                "source_url": hit.source_url,
                "snippet": hit.content[:400],
                "score": round(hit.score, 6),
                "feedback_net": hit.feedback_net,
            }
            for hit in hits
        ]

    async def document(args: DocumentArguments) -> dict:
        doc = db.get_document(args.doc_id, include_inbox=args.include_inbox)
        if doc is None:
            raise ToolError("Document not found among the selected tiers")
        return doc

    async def recent(args: RecentArguments) -> list[dict]:
        return db.list_recent_items(args.limit)

    async def manage(args: SourceArguments) -> list[dict] | dict:
        sources = {source.id: source for source in load_sources(sources_path)}
        if args.action == "list":
            return [
                {
                    "id": source.id,
                    "name": source.name,
                    "type": source.type.value,
                    "enabled": db.upsert_source(source),
                }
                for source in sources.values()
            ]
        if args.source_id not in sources:
            raise ToolError("Provide an existing source_id")
        source = sources[args.source_id]
        db.upsert_source(source)
        override = {"enable": True, "disable": False, "reset": None}[args.action]
        db.set_source_enabled(source, override)
        return {"id": source.id, "enabled": source.enabled if override is None else override}

    async def feedback(args: FeedbackArguments) -> dict:
        if db.get_document(args.doc_id, include_inbox=True) is None:
            raise ToolError(f"Unknown document ID: {args.doc_id}")
        event_id = db.record_feedback(
            doc_id=args.doc_id, action=args.action, channel="cli", note=args.note
        )
        return {"event_id": event_id, "doc_id": args.doc_id, "action": args.action}

    registry.register(
        "search_knowledge",
        "Search local notes and digests with hybrid RRF + time-decay + feedback ranking. "
        "Use short keyword queries. include_inbox also searches explicitly indexed raw items.",
        SearchArguments,
        search,
    )
    registry.register(
        "get_document", "Read an indexed document by its document ID.", DocumentArguments, document
    )
    registry.register(
        "list_recent_items",
        "List recently collected raw items and source links.",
        RecentArguments,
        recent,
    )
    registry.register(
        "manage_sources",
        "List configured sources. Only on explicit user request, enable or disable a source "
        "locally or reset it to the YAML default.",
        SourceArguments,
        manage,
    )
    registry.register(
        "record_feedback",
        "Record user feedback (like, dislike, or bookmark) on a document ID.",
        FeedbackArguments,
        feedback,
    )

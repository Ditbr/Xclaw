"""Local knowledge-base and source tools."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from xclaw.agent.rag import AgenticRAG
from xclaw.config import (
    FEISHU_DIGEST_CHAT_KEY,
    PROFILE_OVERRIDE_KEY,
    Settings,
    load_effective_profile,
    load_effective_sources,
    load_sources,
)
from xclaw.llm.embeddings import EmbeddingProvider
from xclaw.models import MANUAL_SOURCE_ID, SourceConfig, SourceType
from xclaw.pipeline.ingest import IngestError, validate_public_url
from xclaw.storage.db import Database
from xclaw.storage.retrieval import EMBEDDING_REQUIRED, HybridRetriever, RetrievalMode
from xclaw.tools.registry import ToolError, ToolRegistry

if TYPE_CHECKING:
    from xclaw.llm.router import ModelRouter

PROFILE_MAX_LENGTH = 4000
_SOURCE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_GITHUB_REPO = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*/[A-Za-z0-9_.-]{1,100}")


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


class ListSourceArguments(SourceArguments):
    action: Literal["list"] = "list"


class CustomSourceID(ToolArguments):
    source_id: str


class AddCustomSourceArguments(CustomSourceID):
    source_type: Literal["rss", "github", "github_releases"]
    target: str
    name: str = ""


class FeedbackArguments(ToolArguments):
    doc_id: Annotated[str, Field(min_length=1, max_length=128)]
    action: Literal["like", "dislike", "bookmark"]
    note: Annotated[str, Field(max_length=300)] = ""


class ProfileArguments(ToolArguments):
    content: Annotated[str, Field(min_length=1, max_length=PROFILE_MAX_LENGTH)]


class KnowledgeQuestion(ToolArguments):
    question: Annotated[str, Field(min_length=1)]


def manage_sources(
    db: Database, sources_path: Path, args: SourceArguments, *, allow_writes: bool = True
) -> list[dict] | dict:
    if not allow_writes and args.action != "list":
        raise ToolError("该操作仅限管理员执行。")
    sources = {source.id: source for source in load_effective_sources(sources_path, db)}
    if args.action == "list":
        overrides = db.get_source_enabled_overrides() if not allow_writes else {}
        return [
            {
                "id": source.id,
                "name": source.name,
                "type": source.type.value,
                "enabled": (
                    db.upsert_source(source)
                    if allow_writes
                    else overrides.get(source.id, source.enabled)
                ),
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


def _validate_custom_source_id(source_id: str, sources_path: Path) -> None:
    if not _SOURCE_ID.fullmatch(source_id):
        raise ToolError("信源 ID 须以字母或数字开头，最多 128 字符，可包含点、下划线和连字符。")
    if source_id == MANUAL_SOURCE_ID or any(
        source.id == source_id for source in load_sources(sources_path)
    ):
        raise ToolError(f"信源 ID {source_id} 已由系统或 YAML 配置使用。")


async def add_custom_source(
    db: Database, sources_path: Path, args: AddCustomSourceArguments, *, timeout: float = 20.0
) -> SourceConfig:
    source_id = args.source_id.strip()
    _validate_custom_source_id(source_id, sources_path)
    target = args.target.strip()
    if args.source_type == "rss":
        try:
            async with asyncio.timeout(timeout):
                url = await asyncio.to_thread(validate_public_url, target)
        except (IngestError, TimeoutError) as error:
            raise ToolError("RSS 地址须为可解析到公网的 HTTP 或 HTTPS URL。") from error
        source_type, params = SourceType.RSS, {"url": url}
    else:
        owner, _, repo = target.partition("/")
        if not _GITHUB_REPO.fullmatch(target) or len(owner) > 39 or repo in {".", ".."}:
            raise ToolError("GitHub 仓库须使用 owner/repo 格式。")
        source_type, params = SourceType.GITHUB_RELEASES, {"repos": [target]}
    source = SourceConfig(
        id=source_id, name=args.name.strip() or source_id, type=source_type, params=params,
    )
    db.upsert_custom_source(source)
    return source


def remove_custom_source(db: Database, sources_path: Path, source_id: str) -> bool:
    source_id = source_id.strip()
    _validate_custom_source_id(source_id, sources_path)
    return db.delete_custom_source(source_id)


def save_profile_override(db: Database, content: str) -> None:
    if not content.strip() or len(content) > PROFILE_MAX_LENGTH:
        raise ToolError(f"Profile must contain 1 to {PROFILE_MAX_LENGTH} characters")
    db.set_app_setting(PROFILE_OVERRIDE_KEY, content.strip())


def register_knowledge_tools(
    registry: ToolRegistry,
    db: Database,
    sources_path: Path,
    *,
    settings: Settings | None = None,
    provider: EmbeddingProvider | None = None,
    channel: str = "cli",
    retriever: HybridRetriever | None = None,
    allow_source_writes: bool = True,
) -> None:
    retriever = retriever or HybridRetriever(db, settings or Settings(_env_file=None))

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
        return manage_sources(db, sources_path, args, allow_writes=allow_source_writes)

    async def feedback(args: FeedbackArguments) -> dict:
        if db.get_document(args.doc_id, include_inbox=True) is None:
            raise ToolError(f"Unknown document ID: {args.doc_id}")
        event_id = db.record_feedback(
            doc_id=args.doc_id, action=args.action, channel=channel, note=args.note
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
        (
            "List configured sources. Only on explicit user request, enable or disable a source "
            "locally or reset it to its configured default."
            if allow_source_writes
            else "List configured sources."
        ),
        SourceArguments if allow_source_writes else ListSourceArguments,
        manage,
    )
    if allow_source_writes:
        async def add_source(args: AddCustomSourceArguments) -> dict:
            timeout = settings.http_timeout_seconds if settings else 20.0
            source = await add_custom_source(db, sources_path, args, timeout=timeout)
            return source.model_dump(mode="json")

        async def remove_source(args: CustomSourceID) -> dict:
            return {"removed": remove_custom_source(db, sources_path, args.source_id)}

        registry.register(
            "add_custom_source",
            "Add or update an RSS URL or GitHub owner/repo in custom sources on explicit request.",
            AddCustomSourceArguments,
            add_source,
        )
        registry.register(
            "remove_custom_source",
            "Remove a custom source by source_id on explicit request. Keep historical items.",
            CustomSourceID,
            remove_source,
        )
    registry.register(
        "record_feedback",
        "Record user feedback (like, dislike, or bookmark) on a document ID.",
        FeedbackArguments,
        feedback,
    )


def register_assistant_tools(
    registry: ToolRegistry,
    db: Database,
    settings: Settings,
    router: ModelRouter,
    *,
    retriever: HybridRetriever,
    provider: EmbeddingProvider | None = None,
    allow_profile_updates: bool = True,
) -> None:
    async def system_status(args: ToolArguments) -> dict:
        stats = db.get_stats()
        return {
            "sources_count": stats["sources_count"],
            "raw_items_count": stats["raw_items_count"],
            "documents_count": stats["documents_count"],
            "chunks_count": stats["chunks_count"],
            "bound_digest_chat": bool(
                settings.feishu_default_chat_id.strip()
                or (db.get_app_setting(FEISHU_DIGEST_CHAT_KEY) or "").strip()
            ),
        }

    async def read_profile(args: ToolArguments) -> str:
        return load_effective_profile(settings, db)

    async def update_profile(args: ProfileArguments) -> dict:
        save_profile_override(db, args.content)
        return {"updated": True}

    async def ask_knowledge_base(args: KnowledgeQuestion) -> dict:
        rag = AgenticRAG(db, router, settings, retriever=retriever)
        grounded = await rag.answer(args.question, provider=provider)
        return {
            "answer": grounded.answer,
            "citations": [
                source for source in grounded.sources if source["doc_id"] in grounded.cited_doc_ids
            ],
            "doc_ids": grounded.cited_doc_ids,
        }

    registry.register(
        "get_system_status",
        "Show knowledge-base counts and whether digest delivery has a chat destination.",
        ToolArguments,
        system_status,
    )
    registry.register(
        "read_profile", "Read the current user interest profile.", ToolArguments, read_profile
    )
    if allow_profile_updates:
        registry.register(
            "update_profile",
            "Replace the interest profile only when the user explicitly requests a change.",
            ProfileArguments,
            update_profile,
        )
    registry.register(
        "ask_knowledge_base",
        "Run multi-hop retrieval and grounded synthesis for a complex knowledge-base question.",
        KnowledgeQuestion,
        ask_knowledge_base,
    )

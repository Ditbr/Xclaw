"""Storage layer (SQLite WAL + FTS5 + sqlite-vec hybrid retrieval + Markdown Vault)."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

from xclaw.storage.db import Database

if TYPE_CHECKING:
    from xclaw.storage.retrieval import HybridRetriever, RetrievalHit, index_document_chunks
    from xclaw.storage.vault import MarkdownVault, chunk_text

OFFSITE_STATUS_FILENAME = ".offsite-sync.json"

__all__ = [
    "Database",
    "HybridRetriever",
    "MarkdownVault",
    "RetrievalHit",
    "chunk_text",
    "index_document_chunks",
]


def __getattr__(name: str) -> Any:
    if name in {"HybridRetriever", "RetrievalHit", "index_document_chunks"}:
        module = "xclaw.storage.retrieval"
    elif name in {"MarkdownVault", "chunk_text"}:
        module = "xclaw.storage.vault"
    else:
        raise AttributeError(name)
    value = getattr(import_module(module), name)
    globals()[name] = value
    return value

"""Storage layer (SQLite WAL + FTS5 + sqlite-vec hybrid retrieval + Markdown Vault)."""

from xclaw.storage.db import Database
from xclaw.storage.retrieval import HybridRetriever, RetrievalHit, index_document_chunks
from xclaw.storage.vault import MarkdownVault, chunk_text

__all__ = [
    "Database",
    "HybridRetriever",
    "MarkdownVault",
    "RetrievalHit",
    "chunk_text",
    "index_document_chunks",
]

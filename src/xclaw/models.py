"""Core domain models for Xclaw."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from pydantic import BaseModel, Field

TRACKING_QUERY_PREFIXES = ("utm_", "fbclid", "gclid", "spm", "ref_src")


def normalize_url(raw_url: str) -> str:
    """Normalize a URL for reliable deduplication."""
    parsed = urlparse(raw_url.strip())
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/") or "/"
    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not any(k.lower().startswith(prefix) for prefix in TRACKING_QUERY_PREFIXES)
    ]
    filtered_query.sort()
    query = urlencode(filtered_query)
    return urlunparse((scheme, netloc, path, "", query, ""))


def compute_url_hash(url: str) -> str:
    """Compute stable SHA-256 hash of a normalized URL."""
    return hashlib.sha256(normalize_url(url).encode("utf-8")).hexdigest()


class SourceType(StrEnum):
    ARXIV = "arxiv"
    GITHUB_RELEASES = "github_releases"
    RSS = "rss"


class RawItemStatus(StrEnum):
    NEW = "new"
    DEDUPED = "deduped"
    FILTERED = "filtered"
    SYNTHESIZED = "synthesized"
    FAILED = "failed"


class DocumentTier(StrEnum):
    INBOX = "inbox"
    NOTE = "note"
    DIGEST = "digest"


class SourceConfig(BaseModel):
    id: str
    name: str
    type: SourceType
    enabled: bool = True
    params: dict[str, Any] = Field(default_factory=dict)


class SourcesFile(BaseModel):
    sources: list[SourceConfig] = Field(default_factory=list)


class RawItem(BaseModel):
    source_id: str
    source_type: SourceType
    external_id: str
    url: str
    title: str
    summary: str = ""
    content: str = ""
    authors: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    published_at: datetime | None = None
    fetched_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    extra: dict[str, Any] = Field(default_factory=dict)

    @property
    def normalized_url(self) -> str:
        return normalize_url(self.url)

    @property
    def url_hash(self) -> str:
        return compute_url_hash(self.url)


class DocumentRecord(BaseModel):
    doc_id: str
    doc_tier: DocumentTier = DocumentTier.NOTE
    raw_item_id: int | None = None
    cluster_id: int | None = None
    title: str
    source_type: SourceType
    source_url: str
    summary: str
    body_markdown: str
    tags: list[str] = Field(default_factory=list)
    vault_path: str
    published_at: datetime | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class CollectionStats(BaseModel):
    source_id: str
    source_name: str
    fetched: int = 0
    inserted: int = 0
    skipped_duplicate: int = 0
    vault_written: int = 0
    error: str | None = None
    repo_errors: dict[str, str] = Field(default_factory=dict)

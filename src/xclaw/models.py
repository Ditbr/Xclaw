"""Core domain models for Xclaw."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any, Literal
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

TRACKING_QUERY_PREFIXES = ("utm_", "fbclid", "gclid", "spm", "ref_src")
MANUAL_SOURCE_ID = "manual-ingest"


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
    public_url_only: bool = Field(default=False, exclude=True)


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


class SynthesizedNote(BaseModel):
    """Structured output from the L2 model."""

    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    title: Annotated[str, Field(min_length=1, max_length=200)]
    summary: Annotated[str, Field(min_length=1, max_length=4000)]
    key_takeaways: Annotated[
        list[Annotated[str, StringConstraints(min_length=1)]], Field(min_length=1)
    ]
    technical_analysis: Annotated[str, Field(min_length=1, max_length=16000)]
    comparison_with_existing: Annotated[str, Field(max_length=8000)]
    related_doc_ids: list[Annotated[str, StringConstraints(min_length=1)]]
    tags: list[Annotated[str, StringConstraints(min_length=1)]]


class DigestStats(BaseModel):
    """Funnel metrics recorded for a single digest run."""

    fetched: int = Field(default=0, ge=0)
    input_items: int = Field(default=0, ge=0)
    clusters_created: int = Field(default=0, ge=0)
    merged: int = Field(default=0, ge=0)
    filtered: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    selected: int = Field(default=0, ge=0)
    synthesized: int = Field(default=0, ge=0)
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    unpriced_calls: int = Field(default=0, ge=0)
    semantic_dedup: bool = False


class DocumentRecord(BaseModel):
    doc_id: str
    doc_tier: DocumentTier = DocumentTier.NOTE
    raw_item_id: int | None = None
    cluster_id: int | None = None
    title: str
    source_type: SourceType | Literal["digest"]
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
    skipped_stale: int = 0
    vault_written: int = 0
    error: str | None = None
    repo_errors: dict[str, str] = Field(default_factory=dict)

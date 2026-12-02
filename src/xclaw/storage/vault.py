"""Obsidian-compatible Markdown Vault writer and text chunker."""

from __future__ import annotations

import re
from datetime import UTC
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml

from xclaw.models import DocumentRecord, DocumentTier, RawItem

_SLUG_RE = re.compile(r"[^a-zA-Z0-9\u4e00-\u9fff]+")


def slugify(text: str, max_len: int = 48) -> str:
    """Produce a filesystem-safe slug from a title."""
    cleaned = _SLUG_RE.sub("-", text.strip()).strip("-").lower()
    return (cleaned[:max_len].rstrip("-")) or "untitled"


def chunk_text(text: str, max_chars: int = 800, overlap: int = 100) -> list[str]:
    """Split text into overlapping chunks respecting paragraph boundaries."""
    normalized = text.strip()
    if not normalized:
        return []
    if len(normalized) <= max_chars:
        return [normalized]

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", normalized) if p.strip()]
    chunks: list[str] = []
    current = ""

    for para in paragraphs:
        if len(para) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            start = 0
            step = max(1, max_chars - overlap)
            while start < len(para):
                chunks.append(para[start : start + max_chars].strip())
                start += step
            continue

        candidate = f"{current}\n\n{para}" if current else para
        if len(candidate) <= max_chars:
            current = candidate
        else:
            chunks.append(current)
            tail = current[-overlap:].strip() if overlap > 0 else ""
            if tail and len(tail) + len(para) + 2 <= max_chars:
                current = f"{tail}\n\n{para}".strip()
            else:
                current = para

    if current:
        chunks.append(current)

    return chunks


class MarkdownVault:
    """Manages dual-written human-readable Markdown notes with YAML frontmatter."""

    def __init__(self, vault_dir: Path) -> None:
        self.vault_dir = vault_dir

    @staticmethod
    def inbox_doc_id(item: RawItem) -> str:
        return f"doc-{item.url_hash[:12]}"

    def inbox_path(self, item: RawItem) -> Path:
        date_ref = item.published_at or item.fetched_at
        date_folder = date_ref.astimezone(UTC).strftime("%Y-%m-%d")
        filename = f"{self.inbox_doc_id(item)}-{slugify(item.title)}.md"
        return self.vault_dir / "inbox" / date_folder / filename

    def write_inbox_note(
        self, item: RawItem, raw_item_id: int | None = None
    ) -> tuple[DocumentRecord, list[str]]:
        """Write a RawItem to vault/inbox/YYYY-MM-DD/ and return its DocumentRecord and chunks."""
        doc_id = self.inbox_doc_id(item)
        file_path = self.inbox_path(item)
        file_path.parent.mkdir(parents=True, exist_ok=True)

        frontmatter = {
            "doc_id": doc_id,
            "doc_tier": DocumentTier.INBOX.value,
            "source_id": item.source_id,
            "source_type": item.source_type.value,
            "external_id": item.external_id,
            "url": item.url,
            "published_at": item.published_at.astimezone(UTC).isoformat()
            if item.published_at
            else None,
            "fetched_at": item.fetched_at.astimezone(UTC).isoformat(),
            "authors": item.authors,
            "tags": item.tags,
        }
        yaml_block = yaml.safe_dump(
            frontmatter, sort_keys=False, allow_unicode=True
        ).strip()

        body_text = item.content.strip() or item.summary.strip() or "(No content extracted)"
        summary_text = item.summary.strip() or body_text[:400]

        sections = [
            f"---\n{yaml_block}\n---",
            f"# {item.title}",
            f"- **Source**: `{item.source_id}` ({item.source_type.value})",
            f"- **URL**: {item.url}",
        ]
        if item.authors:
            sections.append(f"- **Authors**: {', '.join(item.authors[:8])}")
        if item.extra.get("pdf_url"):
            sections.append(f"- **PDF**: {item.extra['pdf_url']}")

        sections.append("\n## Summary\n")
        sections.append(summary_text)
        if body_text != summary_text:
            sections.append("\n## Content\n")
            sections.append(body_text)

        markdown = "\n".join(sections).strip() + "\n"
        with NamedTemporaryFile(dir=file_path.parent, delete=False) as temp:
            temp_path = Path(temp.name)
        try:
            temp_path.write_text(markdown, encoding="utf-8")
            temp_path.replace(file_path)
        finally:
            temp_path.unlink(missing_ok=True)

        rel_path = str(file_path.relative_to(self.vault_dir))
        doc = DocumentRecord(
            doc_id=doc_id,
            doc_tier=DocumentTier.INBOX,
            raw_item_id=raw_item_id,
            title=item.title,
            source_type=item.source_type,
            source_url=item.url,
            summary=summary_text,
            body_markdown=markdown,
            tags=item.tags,
            vault_path=rel_path,
            published_at=item.published_at,
        )
        chunks = chunk_text(f"{item.title}\n\n{body_text}")
        return doc, chunks

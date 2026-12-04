"""Obsidian-compatible Markdown Vault writer and text chunker."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from typing import Any

import yaml

from xclaw.models import DigestStats, DocumentRecord, DocumentTier, RawItem, SynthesizedNote

_SLUG_RE = re.compile(r"[^a-zA-Z0-9\u4e00-\u9fff]+")
_RUN_ID_RE = re.compile(r"[a-zA-Z0-9_-]{1,120}")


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


def _markdown(frontmatter: dict[str, Any], body: str) -> str:
    yaml_block = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True).strip()
    return f"---\n{yaml_block}\n---\n\n{body}\n"


def markdown_body(markdown: str) -> str:
    """Return Markdown content without its optional YAML frontmatter."""
    if markdown.startswith("---\n"):
        _, separator, body = markdown[4:].partition("\n---\n")
        if separator:
            return body.strip()
    return markdown.strip()


def _wiki_link(doc_id: str, vault_path: str) -> str:
    path = PurePosixPath(vault_path.replace("\\", "/"))
    if not path.name or path.stem == doc_id:
        return f"[[{doc_id}]]"
    return f"[[{path.with_suffix('').as_posix()}|{doc_id}]]"


class MarkdownVault:
    """Manages dual-written human-readable Markdown notes with YAML frontmatter."""

    def __init__(self, vault_dir: Path) -> None:
        self.vault_dir = vault_dir

    @staticmethod
    def inbox_doc_id(item: RawItem) -> str:
        return f"doc-{item.url_hash[:12]}"

    @staticmethod
    def note_doc_id(item: RawItem) -> str:
        return f"note-{item.url_hash[:12]}"

    def inbox_path(self, item: RawItem) -> Path:
        date_ref = item.published_at or item.fetched_at
        date_folder = date_ref.astimezone(UTC).strftime("%Y-%m-%d")
        filename = f"{self.inbox_doc_id(item)}-{slugify(item.title)}.md"
        return self.vault_dir / "inbox" / date_folder / filename

    def build_note(
        self,
        note: SynthesizedNote,
        *,
        item: RawItem,
        raw_item_id: int,
        cluster_id: int,
        sources: list[dict[str, Any]],
        related: list[dict[str, Any]],
        now: datetime,
    ) -> tuple[DocumentRecord, list[str]]:
        """Render the representative item's synthesis for storage and indexing."""
        doc_id = self.note_doc_id(item)
        day = item.fetched_at.astimezone(UTC).date().isoformat()
        relative = Path("notes") / day / f"{doc_id}-{slugify(item.title)}.md"
        source_urls = list(dict.fromkeys([item.url, *(source["url"] for source in sources)]))
        related_by_id = {doc["doc_id"]: doc for doc in related}
        related_ids = [
            related_id
            for related_id in dict.fromkeys(note.related_doc_ids)
            if related_id in related_by_id
        ]
        published_at = item.published_at.astimezone(UTC).isoformat() if item.published_at else None
        frontmatter = {
            "doc_id": doc_id,
            "doc_tier": DocumentTier.NOTE.value,
            "aliases": [doc_id],
            "title": note.title,
            "raw_item_id": raw_item_id,
            "cluster_id": cluster_id,
            "source_type": item.source_type.value,
            "source_urls": source_urls,
            "published_at": published_at,
            "created_at": now.astimezone(UTC).isoformat(),
            "tags": note.tags,
            "related_doc_ids": related_ids,
        }
        sections = [
            f"# {note.title}",
            f"## Summary\n\n{note.summary}",
            "## Key takeaways\n\n" + "\n".join(f"- {point}" for point in note.key_takeaways),
            f"## Technical analysis\n\n{note.technical_analysis}",
        ]
        if note.comparison_with_existing:
            sections.append(f"## Comparison with existing notes\n\n{note.comparison_with_existing}")
        if related_ids:
            links = [
                _wiki_link(related_id, related_by_id[related_id]["vault_path"])
                for related_id in related_ids
            ]
            sections.append("## Related notes\n\n" + "\n".join(f"- {link}" for link in links))
        sections.append("## Sources\n\n" + "\n".join(f"- <{url}>" for url in source_urls))
        body = "\n\n".join(sections)
        record = DocumentRecord(
            doc_id=doc_id,
            raw_item_id=raw_item_id,
            cluster_id=cluster_id,
            title=note.title,
            source_type=item.source_type,
            source_url=item.url,
            summary=note.summary,
            body_markdown=_markdown(frontmatter, body),
            tags=note.tags,
            vault_path=relative.as_posix(),
            published_at=item.published_at,
            created_at=now,
        )
        return record, chunk_text(body)

    def build_digest(
        self,
        run_id: str,
        notes: list[DocumentRecord],
        stats: DigestStats,
        *,
        now: datetime,
    ) -> tuple[DocumentRecord, list[str]]:
        """Render a daily digest keyed by the pipeline run."""
        if not _RUN_ID_RE.fullmatch(run_id):
            raise ValueError(f"Invalid digest run ID: {run_id!r}")
        day = now.astimezone(UTC).date().isoformat()
        doc_id = f"digest-{run_id}"
        title = f"Intelligence Digest {day}"
        summary = f"{len(notes)} synthesized notes from {stats.input_items} raw items."
        frontmatter = {
            "doc_id": doc_id,
            "doc_tier": DocumentTier.DIGEST.value,
            "aliases": [doc_id],
            "title": title,
            "run_id": run_id,
            "created_at": now.astimezone(UTC).isoformat(),
            "note_ids": [note.doc_id for note in notes],
            "stats": stats.model_dump(mode="json"),
        }
        metrics = [
            ("Fetched", stats.fetched),
            ("Raw items considered", stats.input_items),
            ("New clusters", stats.clusters_created),
            ("Merged duplicates", stats.merged),
            ("Semantic deduplication", "Enabled" if stats.semantic_dedup else "Disabled"),
            ("L1 filtered", stats.filtered),
            ("L1 failures", stats.failed),
            ("Selected for L2", stats.selected),
            ("Synthesized notes", stats.synthesized),
            ("Input / output tokens", f"{stats.prompt_tokens:,} / {stats.completion_tokens:,}"),
            ("Recorded cost subtotal", f"${stats.cost_usd:.6f} USD"),
            ("Calls without a price estimate", stats.unpriced_calls),
        ]
        table = "\n".join(
            [
                "| Metric | Value |",
                "| --- | --- |",
                *(f"| {label} | {value} |" for label, value in metrics),
            ]
        )
        sections = [f"# {title}", summary, f"## Funnel stats\n\n{table}", "## New notes"]
        sections.extend(
            f"### {_wiki_link(note.doc_id, note.vault_path)} · {note.title}\n\n{note.summary}"
            for note in notes
        )
        if not notes:
            sections.append("No notes were synthesized in this run.")
        body = "\n\n".join(sections)
        record = DocumentRecord(
            doc_id=doc_id,
            doc_tier=DocumentTier.DIGEST,
            title=title,
            source_type="digest",
            source_url="",
            summary=summary,
            body_markdown=_markdown(frontmatter, body),
            vault_path=f"digests/{day}-{run_id}.md",
            created_at=now,
        )
        return record, chunk_text(body)

    def write_document(self, doc: DocumentRecord) -> Path:
        """Materialize a stored document using an atomic replacement in its directory."""
        relative = Path(doc.vault_path)
        file_path = self.vault_dir / relative
        if (
            relative.is_absolute()
            or ".." in relative.parts
            or not file_path.resolve().is_relative_to(self.vault_dir.resolve())
        ):
            raise ValueError(f"Document path is outside the vault: {doc.vault_path!r}")
        file_path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=file_path.parent, delete=False) as temp:
            temp_path = Path(temp.name)
        try:
            temp_path.write_text(doc.body_markdown, encoding="utf-8")
            temp_path.replace(file_path)
        finally:
            temp_path.unlink(missing_ok=True)
        return file_path

    def write_note(self, doc: DocumentRecord) -> Path:
        """Publish a prepared synthesis note to the vault."""
        if doc.doc_tier != DocumentTier.NOTE:
            raise ValueError("Expected a synthesis note")
        return self.write_document(doc)

    def write_digest(self, doc: DocumentRecord) -> Path:
        """Publish a prepared digest to the vault."""
        if doc.doc_tier != DocumentTier.DIGEST:
            raise ValueError("Expected a digest")
        return self.write_document(doc)

    def write_inbox_note(
        self, item: RawItem, raw_item_id: int | None = None
    ) -> tuple[DocumentRecord, list[str]]:
        """Write a RawItem to vault/inbox/YYYY-MM-DD/ and return its DocumentRecord and chunks."""
        doc_id = self.inbox_doc_id(item)
        file_path = self.inbox_path(item)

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
        yaml_block = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True).strip()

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
        self.write_document(doc)
        chunks = chunk_text(f"{item.title}\n\n{body_text}")
        return doc, chunks

"""Fetch bounded paper sections for arXiv items selected for synthesis."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import asdict, dataclass, field
from html.parser import HTMLParser
from io import BytesIO
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

import httpx

from xclaw.config import Settings
from xclaw.models import RawItem, SourceType
from xclaw.network_policy import resolve_outbound_route_async
from xclaw.pipeline.errors import IngestError
from xclaw.storage.db import Database

logger = logging.getLogger(__name__)

_ARXIV_HOSTS = {"arxiv.org", "www.arxiv.org", "export.arxiv.org", "ar5iv.labs.arxiv.org"}
_ARXIV_ID = re.compile(r"(?:\d{4}\.\d{4,5}|[a-zA-Z][\w.-]*/\d{7})(?:v\d+)?", re.ASCII)
_HTML_MAX_BYTES = 3 * 1024 * 1024
_PDF_MAX_BYTES = 8 * 1024 * 1024
_SOURCES = {
    "arxiv_html": ("arxiv.org", "/html/{paper_id}", _HTML_MAX_BYTES),
    "ar5iv_html": ("ar5iv.labs.arxiv.org", "/html/{paper_id}", _HTML_MAX_BYTES),
    "arxiv_pdf": ("arxiv.org", "/pdf/{paper_id}.pdf", _PDF_MAX_BYTES),
}
_HTTP_ERROR = re.compile(r"Server returned HTTP ([1-5][0-9]{2})")
_SIZE_ERROR = re.compile(r"Response exceeds the [0-9]+ MiB size limit")

_END_SECTION = re.compile(
    r"^(?:\d+\.?\s*)?(?:references|bibliography|acknowledg(?:e)?ments?)\b", re.I
)
_PDF_END_SECTION = re.compile(r"(?:\d+\.?\s*)?(?:references|bibliography)", re.I)
_HEADINGS = {"h1", "h2", "h3", "h4"}
_TOP_HEADINGS = {"h1", "h2"}
_REGIONS = {"body", "main", "article"}
_BLOCK_TAGS = {
    "address",
    "blockquote",
    "br",
    "dd",
    "div",
    "dl",
    "dt",
    "figcaption",
    "figure",
    "li",
    "ol",
    "p",
    "pre",
    "section",
    "table",
    "tr",
    "ul",
}
_VOID_TAGS = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}
_HIDDEN_TAGS = {"head", "script", "style", "noscript", "svg", "nav", "header", "footer", "aside"}
_HIDDEN_CLASSES = {
    "ltx_bibliography",
    "ltx_page_navbar",
    "ltx_page_footer",
    "ltx_toc",
    "ltx_role_refnum",
}


@dataclass
class _HostCircuit:
    consecutive_failures: int = 0
    open_until: float = float("-inf")


@dataclass
class _SourceStats:
    attempted: int = 0
    succeeded: int = 0
    skipped_circuit_open: int = 0


@dataclass
class _FulltextState:
    hosts: dict[str, _HostCircuit] = field(default_factory=dict)
    sources: dict[str, _SourceStats] = field(
        default_factory=lambda: {source: _SourceStats() for source in _SOURCES}
    )
    fallback_abstract: int = 0


_state = _FulltextState()


def reset_arxiv_fulltext_state() -> None:
    """Clear process-local circuits and counters."""
    global _state
    _state = _FulltextState()


def get_arxiv_fulltext_stats() -> dict[str, Any]:
    """Return source attempt counts, abstract fallbacks, and currently open hosts."""
    state = _state
    now = monotonic()
    return {
        "attempted": sum(source.attempted for source in state.sources.values()),
        "succeeded": sum(source.succeeded for source in state.sources.values()),
        "skipped_circuit_open": sum(
            source.skipped_circuit_open for source in state.sources.values()
        ),
        "fallback_abstract": state.fallback_abstract,
        "by_source": {source: asdict(stats) for source, stats in state.sources.items()},
        "open_hosts": sorted(
            host for host, circuit in state.hosts.items() if circuit.open_until > now
        ),
    }


def _failure_reason(error: Exception) -> tuple[str, bool]:
    status = None
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
    elif isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return "timeout", True
    elif isinstance(error, httpx.HTTPError):
        return "network_error", True
    elif isinstance(error, IngestError):
        message = str(error)
        if match := _HTTP_ERROR.fullmatch(message):
            status = int(match[1])
        elif message == "URL fetch timed out":
            return "timeout", True
        elif message in {"Could not fetch the URL", "Could not resolve the URL hostname"}:
            return "network_error", True
        elif message == "arXiv response exceeds the size limit" or _SIZE_ERROR.fullmatch(message):
            return "size_limit", False
    if status is not None and 100 <= status <= 599:
        return f"http_{status}", status == 429 or status >= 500
    return "parse_error", False


def extract_arxiv_id(item: RawItem) -> str | None:
    """Read a canonical paper ID from arXiv URLs only."""
    for url in (item.url, item.extra.get("pdf_url")):
        if not isinstance(url, str):
            continue
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        if parsed.scheme not in {"https", "http"} or parsed.hostname not in _ARXIV_HOSTS:
            continue
        section, _, paper_id = parsed.path.removeprefix("/").partition("/")
        if section == "pdf":
            paper_id = paper_id.removesuffix(".pdf")
        if section in {"abs", "pdf", "html"} and _ARXIV_ID.fullmatch(paper_id):
            return paper_id
    return None


class _PaperSections(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.paragraphs: dict[str, list[str]] = {"document": []}
        self._regions = ["document"]
        self._stopped: set[str] = set()
        self._hidden_tag = ""
        self._hidden_depth = 0
        self._bibliography = False
        self._heading = ""
        self._parts: list[str] = []

    def _flush(self) -> None:
        text = " ".join("".join(self._parts).split())
        self._parts.clear()
        if not text:
            return
        if self._heading in _TOP_HEADINGS and _END_SECTION.match(text):
            self._stopped.update(self._regions)
        elif not self._bibliography:
            paragraph = f"## {text}" if self._heading else text
            for region in set(self._regions) - self._stopped:
                self.paragraphs[region].append(paragraph)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._hidden_tag:
            if tag == self._hidden_tag:
                self._hidden_depth += 1
            if self._bibliography and tag in _TOP_HEADINGS:
                self._heading = tag
            return
        classes = dict(attrs).get("class") or ""
        if tag in _HIDDEN_TAGS or any(noise in classes for noise in _HIDDEN_CLASSES):
            if tag not in _VOID_TAGS:
                self._hidden_tag = tag
                self._hidden_depth = 1
                if "ltx_bibliography" in classes and tag not in _HIDDEN_TAGS and not self._heading:
                    # Keep the section boundary while discarding bibliography contents.
                    self._flush()
                    self._bibliography = True
            return
        if tag in _HEADINGS:
            self._flush()
            self._heading = tag
        elif tag in _REGIONS:
            self._flush()
            self.paragraphs.setdefault(tag, [])
            self._regions.append(tag)
        elif tag in _BLOCK_TAGS and not self._heading:
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        if self._hidden_tag:
            if self._bibliography and tag == self._heading:
                self._flush()
                self._heading = ""
            if tag == self._hidden_tag:
                self._hidden_depth -= 1
                if not self._hidden_depth:
                    if self._bibliography and self._heading:
                        self._flush()
                        self._heading = ""
                    self._hidden_tag = ""
                    self._bibliography = False
            return
        if tag == self._heading:
            self._flush()
            self._heading = ""
        elif len(self._regions) > 1 and tag == self._regions[-1]:
            self._flush()
            self._regions.pop()
        elif tag in _BLOCK_TAGS and not self._heading:
            self._flush()

    def handle_data(self, data: str) -> None:
        if not self._hidden_tag or (self._bibliography and self._heading):
            self._parts.append(data)

    def close(self) -> None:
        super().close()
        self._flush()


def _cap_text(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    prefix = text[:max_chars]
    if not (prefix[-1].isspace() or text[max_chars].isspace()):
        prefix = prefix.rsplit(maxsplit=1)[0] if any(c.isspace() for c in prefix) else prefix
    return prefix.rstrip()


def extract_arxiv_html_sections(html: str, *, max_chars: int = 16_000) -> str:
    """Extract paper headings and paragraphs from arXiv HTML and LaTeXML."""
    parser = _PaperSections()
    parser.feed(html)
    parser.close()
    paragraphs = next(
        parser.paragraphs[tag]
        for tag in ("article", "main", "body", "document")
        if tag in parser.paragraphs
    )
    return _cap_text("\n\n".join(paragraphs), max_chars)


def extract_arxiv_pdf_sections(
    pdf_bytes: bytes, *, max_chars: int = 16_000, max_pages: int = 10
) -> str:
    """Read a bounded prefix of a PDF, stopping at its reference section."""
    if max_chars <= 0 or max_pages <= 0:
        return ""
    try:
        from pypdf import PdfReader
    except ImportError:
        return ""

    sections: list[str] = []
    size = 0
    try:
        for page in PdfReader(BytesIO(pdf_bytes)).pages[:max_pages]:
            for line in (page.extract_text() or "").splitlines():
                line = " ".join(line.split())
                if _PDF_END_SECTION.fullmatch(line):
                    return "\n".join(sections)
                if line:
                    size += len(line) + (1 if sections else 0)
                    sections.append(line)
                    if size >= max_chars:
                        return _cap_text("\n".join(sections), max_chars)
    except Exception as error:
        logger.warning("Could not parse arXiv PDF (%s: parse_error)", type(error).__name__)
        return ""
    return "\n".join(sections)


async def fetch_arxiv_fulltext(
    item: RawItem, settings: Settings, *, client: httpx.AsyncClient | None = None,
    db: Database | None = None,
) -> tuple[str, str] | None:
    """Try the available paper formats in order, falling back to the abstract on failure."""
    if (
        not settings.arxiv_fulltext_enabled
        or item.source_type != SourceType.ARXIV
        or len(item.content.strip()) > len(item.summary.strip()) + 200
        or (paper_id := extract_arxiv_id(item)) is None
    ):
        return None

    # Ingest uses synthesis to publish notes, so defer the import until a fetch is needed.
    from xclaw.pipeline.ingest import fetch_public_https_bytes

    timeout = min(settings.http_timeout_seconds, settings.arxiv_fulltext_timeout_seconds)
    max_chars = settings.arxiv_fulltext_max_chars
    proxy_url = settings.outbound_proxy_url.strip()
    route = await resolve_outbound_route_async(settings, db)
    proxy_options = (
        {"route": route} if route.selected else {"proxy_url": proxy_url} if proxy_url else {}
    )
    state = _state
    for source, (host, path, max_bytes) in _SOURCES.items():
        circuit = state.hosts.setdefault(host, _HostCircuit())
        source_stats = state.sources[source]
        if circuit.open_until > monotonic():
            source_stats.skipped_circuit_open += 1
            continue
        url = f"https://{host}{path.format(paper_id=paper_id)}"
        source_stats.attempted += 1
        try:
            if client is None:
                body = await fetch_public_https_bytes(
                    url, timeout_seconds=timeout, max_bytes=max_bytes, **proxy_options,
                )
            else:
                async with asyncio.timeout(timeout):
                    response = await client.get(url, timeout=timeout, follow_redirects=False)
                response.raise_for_status()
                body = response.content
                if len(body) > max_bytes:
                    raise IngestError("arXiv response exceeds the size limit")
            if source == "arxiv_pdf":
                text = await asyncio.to_thread(
                    extract_arxiv_pdf_sections, body, max_chars=max_chars
                )
            else:
                text = extract_arxiv_html_sections(
                    body.decode("utf-8", "replace"), max_chars=max_chars
                )
        except Exception as error:
            reason, transient = _failure_reason(error)
            now = monotonic()
            if circuit.open_until <= now:
                if transient:
                    circuit.consecutive_failures += 1
                    cooldown = settings.arxiv_fulltext_cooldown_seconds
                    if cooldown and (
                        circuit.consecutive_failures >= settings.arxiv_fulltext_failure_threshold
                    ):
                        circuit.open_until = now + cooldown
                        logger.warning("arXiv fulltext circuit opened for %s", host)
                else:
                    circuit.consecutive_failures = 0
                missing_or_rejected = reason.startswith("http_") and not transient
                level = logging.INFO if missing_or_rejected else logging.WARNING
                logger.log(
                    level, "Could not enrich paper via %s (%s: %s)",
                    source, type(error).__name__, reason,
                )
            continue
        if len(text) >= 800:
            circuit.consecutive_failures = 0
            circuit.open_until = float("-inf")
            source_stats.succeeded += 1
            return text, source
        if circuit.open_until <= monotonic():
            circuit.consecutive_failures = 0
    state.fallback_abstract += 1
    return None

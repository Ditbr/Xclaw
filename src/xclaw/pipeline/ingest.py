"""Archive public URLs and document attachments as L2 knowledge notes."""

from __future__ import annotations

import asyncio
import io
import ipaddress
import logging
import re
import socket
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from html.parser import HTMLParser
from pathlib import PurePath
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote, urljoin, urlsplit
from uuid import uuid4
from weakref import WeakValueDictionary

import httpx

from xclaw.collectors.arxiv import ARXIV_API_URL, ArxivCollector
from xclaw.collectors.base import USER_AGENT, clean_text, parse_datetime
from xclaw.config import Settings, has_api_key
from xclaw.llm.vision import _MAX_IMAGE_BYTES, analyze_image, detect_image_mime
from xclaw.models import (
    MANUAL_SOURCE_ID,
    DocumentRecord,
    RawItem,
    RawItemStatus,
    SourceConfig,
    SourceType,
    compute_url_hash,
    normalize_url,
)
from xclaw.network_policy import OutboundRoute, resolve_outbound_route_async
from xclaw.pipeline.errors import IngestError
from xclaw.pipeline.office import (
    LEGACY_OFFICE_MESSAGE,
    LEGACY_OFFICE_SUFFIXES,
    OFFICE_ATTACHMENT_SUFFIXES,
    NoOfficeTextError,
    extract_office_images,
    extract_office_text,
    truncate_office_text,
    validate_office_size,
)
from xclaw.pipeline.synthesize import run_synthesis
from xclaw.storage.db import Database
from xclaw.storage.retrieval import index_document_chunks
from xclaw.storage.vault import MarkdownVault

if TYPE_CHECKING:
    from PIL import Image
    from pypdf import PdfReader

    from xclaw.llm.embeddings import EmbeddingProvider
    from xclaw.llm.router import ModelRouter

Resolver = Callable[..., list]
logger = logging.getLogger(__name__)
_MAX_BODY = 2 * 1024 * 1024
_MAX_TEXT = 12_000
_MAX_PDF_BYTES = 10 * 1024 * 1024
_MAX_PDF_CHARS = _MAX_TEXT
_MAX_TEXT_ATTACHMENT_BYTES = 2 * 1024 * 1024
_TEXT_ATTACHMENT_SUFFIXES = (".txt", ".md", ".markdown", ".csv")
_BINARY_TEXT_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0e-\x1f\x7f-\x9f]")
_PDF_OCR_MAX_EDGE = 2048
_PDF_OCR_PROMPT = (
    "请将这张 PDF 页面图片中的所有可辨认文字转录为结构化 Markdown。"
    "保留标题、段落、列表和层级，按行列转录表格，并用嵌套列表保留思维导图的节点和分支关系。"
    "只输出图片中能看清的内容，不要猜测、补写或编造看不清的文字。"
)
_OFFICE_OCR_PROMPT = (
    "请将这张 Office 文档内嵌图片中的所有可辨认文字转录为结构化 Markdown。"
    "保留标题、段落、列表和层级，按行列转录表格，并用嵌套列表保留思维导图的节点和分支关系。"
    "只输出图片中能看清的内容，不要猜测、补写或编造看不清的文字。"
)
_MAX_REDIRECTS = 3
_REDIRECT_CODES = {301, 302, 303, 307, 308}
_GITHUB_API = "https://api.github.com"
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.IGNORECASE | re.ASCII)
_NUMERIC_HOST = re.compile(r"(?:[0-9]+|0x[0-9a-f]+)(?:\.(?:[0-9]+|0x[0-9a-f]+))*")
_INTERNAL_SUFFIXES = (".localhost", ".local", ".internal", ".arpa")
_ARXIV_ID = re.compile(r"(?:\d{4}\.\d{4,5}|[a-zA-Z][\w.-]*/\d{7})(?:v\d+)?", re.ASCII)
_HIDDEN_TAGS = {"script", "style", "noscript", "svg"}
_BLOCK_TAGS = {
    "article",
    "blockquote",
    "br",
    "div",
    "footer",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "header",
    "li",
    "main",
    "p",
    "pre",
    "section",
    "td",
    "tr",
}
_INGEST_LOCKS: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()


class _NoPdfText(IngestError):
    def __init__(self, title: str) -> None:
        super().__init__("PDF contains no extractable text")
        self.title = title


@dataclass(frozen=True)
class FetchedPage:
    url: str
    title: str
    summary: str
    content: str
    source_type: SourceType
    authors: list[str]
    published_at: datetime | None


@dataclass(frozen=True)
class IngestResult:
    doc: DocumentRecord
    already_exists: bool
    indexed_vectors: int


def _parse_url(url: str) -> httpx.URL:
    if not url or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url):
        raise IngestError("Enter a single HTTP or HTTPS URL")
    if "\\" in url:
        raise IngestError("Backslashes are not allowed in URLs")
    try:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError
        if parts.username is not None or parts.password is not None or parts.port == 0:
            raise ValueError
        parsed = httpx.URL(url)
        host = parsed.raw_host.decode("ascii").removesuffix(".")
        if "%" in host:
            raise ValueError
        if ":" in host:
            ipaddress.IPv6Address(host)
        elif len(host) > 253 or not all(_HOST_LABEL.fullmatch(label) for label in host.split(".")):
            raise ValueError
    except (ValueError, httpx.InvalidURL) as error:
        raise IngestError("Enter a valid HTTP or HTTPS URL without credentials") from error
    return parsed.copy_with(fragment=None)


def _is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if mapped := ip.ipv4_mapped:
            return _is_public(mapped)
        if ip.sixtofour or ip.teredo or ip in ipaddress.IPv6Network("64:ff9b::/96"):
            return False
    return ip.is_global and not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _resolve_public_url(url: str, resolver: Resolver | None) -> tuple[httpx.URL, str]:
    parsed = _parse_url(url)
    host = parsed.raw_host.decode("ascii")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        # Validate literals independently so an injected resolver cannot mask them.
        literal = ipaddress.ip_address(host.removesuffix("."))
    except ValueError:
        literal = None
    if literal is not None and not _is_public(literal):
        raise IngestError("URL must resolve only to public IP addresses")
    try:
        records = (resolver or socket.getaddrinfo)(host, port, type=socket.SOCK_STREAM)
        addresses = [ipaddress.ip_address(record[4][0]) for record in records]
    except (OSError, ValueError) as error:
        raise IngestError("Could not resolve the URL hostname") from error
    if not addresses or any(not _is_public(address) for address in addresses):
        raise IngestError("URL must resolve only to public IP addresses")
    return parsed, str(literal or addresses[0])


def validate_public_url(url: str, *, resolver: Resolver | None = None) -> str:
    """Validate URL syntax and every DNS answer. Async callers must offload DNS."""
    parsed, _ = _resolve_public_url(url.strip(), resolver)
    return str(parsed)


def _validate_proxy_target(url: str) -> httpx.URL:
    target = _parse_url(url)
    host = target.raw_host.decode("ascii").removesuffix(".").lower()
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        # Proxies may interpret shorthand, octal, and hexadecimal IPv4 as IP literals.
        if _NUMERIC_HOST.fullmatch(host):
            raise IngestError("URL must resolve only to public IP addresses") from None
        if "." not in host or host.endswith(_INTERNAL_SUFFIXES):
            raise IngestError("URL must use a public hostname") from None
    else:
        if not _is_public(literal):
            raise IngestError("URL must resolve only to public IP addresses")
    return target


def _public_fetch_client(
    proxy_url: str, route: OutboundRoute | None = None,
) -> httpx.AsyncClient:
    effective_proxy = route.proxy_url if route is not None and route.selected else proxy_url
    if effective_proxy:
        try:
            proxy = httpx.URL(effective_proxy)
            if proxy.scheme not in {"http", "https", "socks5", "socks5h"} or not proxy.host:
                raise ValueError
        except (ValueError, httpx.InvalidURL):
            raise IngestError("Invalid outbound proxy URL") from None
    options = (
        route.client_kwargs(legacy_proxy_url=proxy_url, legacy_trust_env=False)
        if route is not None
        else {**({"proxy": proxy_url} if proxy_url else {}), "trust_env": False}
    )
    return httpx.AsyncClient(
        **options, follow_redirects=False, limits=httpx.Limits(max_keepalive_connections=0),
    )


def _routed_public_fetch_client(
    proxy_url: str, route: OutboundRoute | None,
) -> httpx.AsyncClient:
    if route is not None and route.selected:
        return _public_fetch_client(proxy_url, route)
    return _public_fetch_client(proxy_url)


async def _fetch(
    url: str,
    *,
    client: httpx.AsyncClient,
    timeout_seconds: float,
    resolver: Resolver | None,
    pin_dns: bool,
    proxied: bool = False,
    headers: dict[str, str] | None = None,
    max_bytes: int = _MAX_BODY,
    https_only: bool = False,
) -> tuple[str, httpx.Response]:
    request_headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "identity", **(headers or {})}
    size_error = f"Response exceeds the {max_bytes // (1024 * 1024)} MiB size limit"
    try:
        async with asyncio.timeout(timeout_seconds):
            for hop in range(_MAX_REDIRECTS + 1):
                if https_only and _parse_url(url).scheme != "https":
                    raise IngestError("URL must use HTTPS")
                if proxied:
                    target, address = _validate_proxy_target(url), None
                else:
                    target, address = await asyncio.to_thread(_resolve_public_url, url, resolver)
                request_url = target
                hop_headers = request_headers.copy()
                extensions = {}
                if pin_dns and address is not None:
                    # Connect to the checked address while retaining HTTP Host and TLS verification.
                    request_url = target.copy_with(host=address)
                    hop_headers["Host"] = target.netloc.decode("ascii")
                    extensions["sni_hostname"] = target.raw_host.decode("ascii").removesuffix(".")
                async with client.stream(
                    "GET",
                    request_url,
                    headers=hop_headers,
                    extensions=extensions,
                    timeout=timeout_seconds,
                    follow_redirects=False,
                    auth=None,
                ) as response:
                    if response.status_code in _REDIRECT_CODES:
                        location = response.headers.get("location")
                        if not location or hop == _MAX_REDIRECTS:
                            raise IngestError("Invalid redirect or too many redirects (maximum 3)")
                        next_url = _parse_url(urljoin(str(target), location))
                        if (next_url.scheme, next_url.host, next_url.port) != (
                            target.scheme,
                            target.host,
                            target.port,
                        ):
                            request_headers.pop("Authorization", None)
                        url = str(next_url)
                        continue
                    response.raise_for_status()
                    encoding = response.headers.get("content-encoding", "identity")
                    if encoding.lower().strip() != "identity":
                        raise IngestError("Server ignored the request for an uncompressed response")
                    size = response.headers.get("content-length", "").lstrip("0")
                    if (
                        size.isascii()
                        and size.isdecimal()
                        and (len(size) > len(str(max_bytes)) or int(size) > max_bytes)
                    ):
                        raise IngestError(size_error)
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(body) + len(chunk) > max_bytes:
                            raise IngestError(size_error)
                        body.extend(chunk)
                    return str(target), httpx.Response(
                        response.status_code, headers=response.headers, content=bytes(body)
                    )
    except httpx.HTTPStatusError as error:
        raise IngestError(f"Server returned HTTP {error.response.status_code}") from error
    except (TimeoutError, httpx.TimeoutException) as error:
        raise IngestError("URL fetch timed out") from error
    except httpx.HTTPError as error:
        raise IngestError("Could not fetch the URL") from error
    raise IngestError("Too many redirects")


class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hidden: list[str] = []
        self.in_title = False
        self.title: list[str] = []
        self.description = ""
        self.body: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _HIDDEN_TAGS:
            self.hidden.append(tag)
        if self.hidden:
            return
        if tag == "title":
            self.in_title = True
        elif tag == "meta":
            fields = dict(attrs)
            if (fields.get("name") or "").lower() == "description" and not self.description:
                self.description = fields.get("content") or ""
        elif tag in _BLOCK_TAGS:
            self.body.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
            return
        if tag == "title":
            self.in_title = False
        elif tag in _BLOCK_TAGS:
            self.body.append(" ")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            (self.title if self.in_title else self.body).append(data)


def _clean(text: str) -> str:
    return " ".join(text.split())[:_MAX_TEXT]


def _json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as error:
        raise IngestError("GitHub returned invalid JSON") from error
    if not isinstance(payload, dict):
        raise IngestError("GitHub returned an unexpected response")
    return payload


def _string(value: Any) -> str:
    return value if isinstance(value, str) else ""


async def fetch_public_rss(
    url: str, *, timeout_seconds: float, proxy_url: str = "",
    route: OutboundRoute | None = None,
) -> bytes:
    """Fetch a runtime RSS feed, validating each redirect target."""
    proxy_url = proxy_url.strip()
    effective_proxy = route.proxy_url if route is not None and route.selected else proxy_url
    async with _routed_public_fetch_client(proxy_url, route) as client:
        _, response = await _fetch(
            url, client=client, timeout_seconds=timeout_seconds, resolver=None,
            pin_dns=not effective_proxy, proxied=bool(effective_proxy),
        )
        return response.content


async def fetch_public_https_bytes(
    url: str, *, timeout_seconds: float, max_bytes: int, client: httpx.AsyncClient | None = None,
    proxy_url: str = "", route: OutboundRoute | None = None,
) -> bytes:
    """Fetch a bounded HTTPS resource, validating each redirect."""
    proxy_url = proxy_url.strip()
    effective_proxy = route.proxy_url if route is not None and route.selected else proxy_url
    session = (
        _routed_public_fetch_client(proxy_url, route)
        if client is None or effective_proxy or (route is not None and route.selected)
        else nullcontext(client)
    )
    async with session as fetch_client:
        _, response = await _fetch(
            url, client=fetch_client, timeout_seconds=timeout_seconds, resolver=None,
            pin_dns=not effective_proxy, proxied=bool(effective_proxy), max_bytes=max_bytes,
            https_only=True, headers={"Connection": "close"},
        )
        return response.content


async def fetch_url_content(
    url: str,
    *,
    settings: Settings,
    client: httpx.AsyncClient | None = None,
    resolver: Resolver | None = None,
    db: Database | None = None,
) -> FetchedPage:
    """Fetch a public page or structured source. Inject a trusted client for tests."""
    parsed = _parse_url(url.strip())
    if client is not None:
        return await _extract(parsed, settings, client, resolver, pin_dns=False)
    proxy_url = settings.outbound_proxy_url.strip()
    route = await resolve_outbound_route_async(settings, db)
    effective_proxy = route.proxy_url if route.selected else proxy_url
    async with _routed_public_fetch_client(proxy_url, route) as safe_client:
        return await _extract(
            parsed, settings, safe_client, resolver,
            pin_dns=not effective_proxy, proxied=bool(effective_proxy),
        )


async def _extract(
    url: httpx.URL,
    settings: Settings,
    client: httpx.AsyncClient,
    resolver: Resolver | None,
    *,
    pin_dns: bool,
    proxied: bool = False,
) -> FetchedPage:
    async def fetch(target: str, **headers: str) -> tuple[str, httpx.Response]:
        return await _fetch(
            target,
            client=client,
            timeout_seconds=settings.http_timeout_seconds,
            resolver=resolver,
            pin_dns=pin_dns,
            proxied=proxied,
            headers=headers,
        )

    async def validate_source() -> None:
        if proxied:
            _validate_proxy_target(str(url))
            return
        try:
            async with asyncio.timeout(settings.http_timeout_seconds):
                await asyncio.to_thread(validate_public_url, str(url), resolver=resolver)
        except TimeoutError as error:
            raise IngestError("URL validation timed out") from error

    host = url.host.removesuffix(".").lower()
    path = urlsplit(str(url)).path.strip("/")
    section, _, paper_id = path.partition("/")
    paper_id = unquote(paper_id).removesuffix(".pdf")
    if host in {"arxiv.org", "www.arxiv.org"} and section in {"abs", "pdf"}:
        if not _ARXIV_ID.fullmatch(paper_id):
            raise IngestError("Invalid arXiv paper ID")
        await validate_source()
        target = str(httpx.URL(ARXIV_API_URL, params={"id_list": paper_id}))
        _, response = await fetch(target, Accept="application/atom+xml, application/xml")
        try:
            papers = ArxivCollector._parse_atom(MANUAL_SOURCE_ID, response.text)
        except (ValueError, ET.ParseError) as error:
            raise IngestError("arXiv returned invalid paper metadata") from error
        if not papers:
            raise IngestError("arXiv paper was not found")
        paper = papers[0]
        return FetchedPage(
            str(url),
            paper.title,
            paper.summary,
            paper.content,
            SourceType.ARXIV,
            paper.authors,
            paper.published_at,
        )

    if host == "github.com":
        parts = path.split("/", maxsplit=4)
        repo_url = len(parts) == 2
        release_url = len(parts) == 5 and parts[2:4] == ["releases", "tag"] and bool(parts[4])
        if (repo_url or release_url) and all(
            re.fullmatch(r"[a-zA-Z0-9_.-]+", part) and part not in {".", ".."} for part in parts[:2]
        ):
            await validate_source()
            return await _github_page(str(url), parts, release_url, settings, fetch)

    final_url, response = await fetch(
        str(url), Accept="text/html, text/plain, application/xhtml+xml"
    )
    media_type = _media_type(response)
    if not (media_type.startswith("text/") or media_type == "application/xhtml+xml"):
        raise IngestError("URL does not contain an HTML or text webpage")
    text = response.text
    if "\x00" in text:
        raise IngestError("URL returned binary content")
    title = summary = ""
    if media_type in {"text/html", "application/xhtml+xml"}:
        parser = _PageParser()
        try:
            parser.feed(text)
            parser.close()
        except (AssertionError, ValueError) as error:
            raise IngestError("Could not parse the webpage HTML") from error
        title = _clean("".join(parser.title))[:200]
        summary = _clean(parser.description)[:2400]
        text = "".join(parser.body)
    content = _clean(text)
    if not content and not summary:
        raise IngestError("Webpage contains no readable text")
    return FetchedPage(
        final_url, title or url.host, summary or content[:500], content, SourceType.RSS, [], None
    )


def _media_type(response: httpx.Response) -> str:
    return response.headers.get("content-type", "").split(";", 1)[0].strip().lower()


async def _github_page(
    url: str,
    parts: list[str],
    release: bool,
    settings: Settings,
    fetch: Callable,
) -> FetchedPage:
    owner, repo = parts[:2]
    target = f"{_GITHUB_API}/repos/{owner}/{repo}"
    headers = {"Accept": "application/vnd.github+json"}
    if has_api_key(settings.github_token):
        headers["Authorization"] = f"Bearer {settings.github_token.strip()}"
    if release:
        tag = unquote(parts[4])
        if tag in {".", ".."}:
            raise IngestError("Invalid GitHub release tag")
        target += f"/releases/tags/{quote(tag, safe='')}"
    _, response = await fetch(target, **headers)
    payload = _json_object(response)
    if release:
        body = _string(payload.get("body"))
        author = payload.get("author")
        login = _string(author.get("login")) if isinstance(author, dict) else ""
        return FetchedPage(
            url,
            _clean(_string(payload.get("name"))) or f"{owner}/{repo} {tag}",
            clean_text(body[:_MAX_TEXT])[:500],
            body[:_MAX_TEXT],
            SourceType.GITHUB_RELEASES,
            [login] if login else [],
            parse_datetime(_string(payload.get("published_at"))),
        )

    description = _clean(_string(payload.get("description")))
    content = description
    headers["Accept"] = "application/vnd.github.raw+json"
    try:
        _, readme = await fetch(f"{target}/readme", **headers)
        media_type = _media_type(readme)
        if (
            media_type.startswith("text/") or media_type in {"", "application/vnd.github.raw+json"}
        ) and "\x00" not in readme.text:
            content = readme.text.strip()[:_MAX_TEXT] or content
    except IngestError:
        pass
    return FetchedPage(
        url,
        _clean(_string(payload.get("full_name"))) or f"{owner}/{repo}",
        description[:2400],
        content,
        SourceType.GITHUB_RELEASES,
        [owner],
        parse_datetime(_string(payload.get("created_at"))),
    )


async def ingest_url(
    url: str,
    *,
    db: Database,
    settings: Settings,
    router: ModelRouter,
    vault: MarkdownVault | None = None,
    embed_provider: EmbeddingProvider | None = None,
    client: httpx.AsyncClient | None = None,
    resolver: Resolver | None = None,
) -> IngestResult:
    """Archive a URL and resume unfinished publication or indexing on a retry."""
    requested_url = str(_parse_url(url.strip()))
    normalized_url = normalize_url(requested_url)
    async def make_item(url: str) -> RawItem:
        page = await fetch_url_content(
            requested_url, settings=settings, client=client, resolver=resolver, db=db,
        )
        return RawItem(
            source_id=MANUAL_SOURCE_ID,
            source_type=page.source_type,
            external_id=compute_url_hash(url),
            url=url,
            title=page.title,
            summary=page.summary,
            content=page.content,
            authors=page.authors,
            published_at=page.published_at,
            extra={"fetched_url": page.url} if page.url != requested_url else {},
        )

    return await _publish_ingest(
        normalized_url, make_item, db=db, settings=settings, router=router,
        vault=vault, embed_provider=embed_provider,
    )


def _validate_pdf_size(data: bytes) -> None:
    if not data:
        raise IngestError("PDF file is empty")
    if len(data) > _MAX_PDF_BYTES:
        raise IngestError("PDF exceeds the 10 MiB size limit")


def _open_pdf(data: bytes) -> PdfReader:
    _validate_pdf_size(data)
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        raise IngestError("Encrypted PDFs cannot be read")
    return reader


def extract_pdf_text(
    data: bytes, *, max_chars: int = _MAX_PDF_CHARS, max_pages: int = 40
) -> tuple[str, str]:
    """Return the PDF metadata title and bounded text from its first pages."""
    try:
        reader = _open_pdf(data)
        metadata = reader.metadata
        title = _clean(_string(metadata.title)) if metadata else ""
        parts = []
        remaining = max_chars
        for index in range(min(max_pages, len(reader.pages))):
            available = remaining - (2 if parts else 0)
            if available <= 0:
                break
            text = (reader.pages[index].extract_text() or "").strip()
            if text:
                parts.append(text[:available])
                remaining = available - len(parts[-1])
    except IngestError:
        raise
    except Exception as error:
        raise IngestError("Could not read the PDF") from error
    content = "\n\n".join(parts).strip()
    if not content:
        raise _NoPdfText(title)
    return title, content


def _encode_pdf_image(
    image: Image.Image | None, raw: bytes, min_edge: int
) -> tuple[int, bytes] | None:
    from PIL import Image

    if image is not None:
        width, height = image.size
        if min(width, height) < min_edge:
            return None
        try:
            if image.has_transparency_data:
                rgba = image.convert("RGBA")
                rgb = Image.new("RGB", rgba.size, "white")
                rgb.paste(rgba, mask=rgba.getchannel("A"))
            else:
                rgb = image.convert("RGB")
            output = io.BytesIO()
            rgb.save(output, format="JPEG", quality=90, optimize=True)
            if output.tell() > _MAX_IMAGE_BYTES:
                rgb.thumbnail((_PDF_OCR_MAX_EDGE, _PDF_OCR_MAX_EDGE), Image.Resampling.LANCZOS)
                output = io.BytesIO()
                rgb.save(output, format="JPEG", quality=90, optimize=True)
            return width * height, output.getvalue()
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            logger.debug("Could not convert embedded PDF image to JPEG", exc_info=True)

    try:
        detect_image_mime(raw)
        with Image.open(io.BytesIO(raw)) as fallback:
            width, height = fallback.size
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None
    if min(width, height) < min_edge:
        return None
    return width * height, raw


def extract_pdf_images(
    data: bytes, *, max_pages: int = 5, max_images: int = 5, min_edge: int = 64
) -> list[tuple[int, bytes]]:
    """Return embedded images in page order, largest first within each page."""
    try:
        reader = _open_pdf(data)
        extracted = []
        for index in range(min(max_pages, len(reader.pages))):
            remaining = max_images - len(extracted)
            if remaining <= 0:
                break
            images = reader.pages[index].images
            image_keys = images.keys()
            candidates = []
            for key in image_keys:
                try:
                    image = images[key]
                except Exception:
                    logger.debug(
                        "Could not decode embedded PDF image on page %s", index + 1, exc_info=True
                    )
                    continue
                candidate = _encode_pdf_image(getattr(image, "image", None), image.data, min_edge)
                if candidate is not None:
                    candidates.append(candidate)
            candidates.sort(key=lambda candidate: candidate[0], reverse=True)
            extracted.extend((index + 1, encoded) for _, encoded in candidates[:remaining])
    except IngestError:
        raise
    except Exception as error:
        raise IngestError("Could not read the PDF") from error
    return extracted


def _attachment_basename(filename: str, default: str) -> str:
    basename = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    basename = "".join(char for char in basename if char.isprintable())[:160]
    return basename if basename and basename not in {".", ".."} else default


async def ingest_pdf_bytes(
    data: bytes,
    filename: str,
    *,
    db: Database,
    settings: Settings,
    router: ModelRouter,
    vault: MarkdownVault | None = None,
    embed_provider: EmbeddingProvider | None = None,
) -> IngestResult:
    """Archive a Feishu PDF once per file content, even if it is uploaded under another name."""
    _validate_pdf_size(data)
    digest = sha256(data).hexdigest()
    external_id = f"pdf:{digest}"
    basename = _attachment_basename(filename, "document.pdf")
    safe_name = quote(basename, safe="")

    async def make_item(url: str) -> RawItem:
        try:
            title, content = await asyncio.to_thread(extract_pdf_text, data)
        except _NoPdfText as error:
            title = error.title
            images = await asyncio.to_thread(extract_pdf_images, data)
            if not images:
                raise IngestError("PDF 未检测到可提取文字或内嵌图片，暂无法解析。") from None
            if not has_api_key(settings.vision_api_key):
                raise IngestError(
                    "该 PDF 为扫描件或图片型文档（无可提取文字），"
                    "请配置 XCLAW_VISION_API_KEY 以启用视觉 OCR 解析。"
                ) from None
            parts = []
            for page_no, image in images:
                text = await analyze_image(
                    image, prompt=_PDF_OCR_PROMPT, settings=settings, db=db,
                    run_id=f"pdf-ocr-{digest[:12]}-p{page_no}", max_tokens=1500,
                    max_edge=_PDF_OCR_MAX_EDGE,
                )
                parts.append(text if len(images) == 1 else f"## 第 {page_no} 页\n{text}")
            content = "\n\n".join(parts)[:_MAX_PDF_CHARS]
        return RawItem(
            source_id=MANUAL_SOURCE_ID,
            source_type=SourceType.RSS,
            external_id=external_id,
            url=url,
            title=title or basename,
            summary=_clean(content)[:500],
            content=content,
        )

    return await _publish_ingest(
        f"feishu://file/{digest[:16]}/{safe_name}", make_item, db=db, settings=settings,
        router=router, vault=vault, embed_provider=embed_provider, content_external_id=external_id,
    )


async def ingest_office_bytes(
    data: bytes,
    filename: str,
    *,
    db: Database,
    settings: Settings,
    router: ModelRouter,
    vault: MarkdownVault | None = None,
    embed_provider: EmbeddingProvider | None = None,
) -> IngestResult:
    """Archive an Office attachment once per file content."""
    suffix = PurePath(filename.strip()).suffix.lower()
    if suffix in LEGACY_OFFICE_SUFFIXES:
        raise IngestError(LEGACY_OFFICE_MESSAGE)
    if suffix not in OFFICE_ATTACHMENT_SUFFIXES:
        raise IngestError("Office 附件须为 .docx、.pptx 或 .xlsx 格式。")
    validate_office_size(data)

    digest = sha256(data).hexdigest()
    external_id = f"office:{digest}"
    basename = _attachment_basename(filename, f"document{suffix}")
    safe_name = quote(basename, safe="")

    async def make_item(url: str) -> RawItem:
        try:
            title, content = await asyncio.to_thread(extract_office_text, data, suffix)
        except NoOfficeTextError as error:
            title = error.title
            if suffix == ".xlsx":
                raise IngestError(str(error)) from None
            images = await asyncio.to_thread(extract_office_images, data, suffix)
            if not images:
                raise IngestError(str(error)) from None
            if not has_api_key(settings.vision_api_key):
                raise IngestError(
                    "该 Office 文档仅含内嵌图片，请配置 XCLAW_VISION_API_KEY 以启用视觉 OCR 解析。"
                ) from None
            sections = []
            for number, (_, image) in enumerate(images, 1):
                text = await analyze_image(
                    image, prompt=_OFFICE_OCR_PROMPT, settings=settings, db=db,
                    run_id=f"office-ocr-{digest[:12]}-i{number}", max_tokens=1500, max_edge=2048,
                )
                if text := text.strip():
                    sections.append(text if len(images) == 1 else f"## 图片 {number}\n\n{text}")
            content = truncate_office_text("\n\n".join(sections))
            if not content:
                raise IngestError(str(error)) from None
        return RawItem(
            source_id=MANUAL_SOURCE_ID,
            source_type=SourceType.RSS,
            external_id=external_id,
            url=url,
            title=title or basename,
            summary=_clean(content)[:500],
            content=content,
        )

    return await _publish_ingest(
        f"feishu://file/{digest[:16]}/{safe_name}", make_item, db=db, settings=settings,
        router=router, vault=vault, embed_provider=embed_provider, content_external_id=external_id,
    )


async def ingest_text_bytes(
    data: bytes,
    filename: str,
    *,
    db: Database,
    settings: Settings,
    router: ModelRouter,
    vault: MarkdownVault | None = None,
    embed_provider: EmbeddingProvider | None = None,
) -> IngestResult:
    """Archive a plain text, Markdown, or CSV attachment once per file content."""
    if not filename.strip().lower().endswith(_TEXT_ATTACHMENT_SUFFIXES):
        raise IngestError("文本附件须为 TXT、Markdown 或 CSV 格式。")
    if len(data) > _MAX_TEXT_ATTACHMENT_BYTES:
        raise IngestError("文本附件超过 2 MiB 大小限制。")

    digest = sha256(data).hexdigest()
    external_id = f"text:{digest}"
    basename = _attachment_basename(filename, "document.txt")
    safe_name = quote(basename, safe="")

    async def make_item(url: str) -> RawItem:
        for encoding in ("utf-8-sig", "utf-8", "gb18030"):
            try:
                content = data.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        else:
            raise IngestError("文本附件编码无法识别，请使用 UTF-8 或 GB18030。")
        if _BINARY_TEXT_CONTROLS.search(content):
            raise IngestError("文本附件包含二进制数据。")
        content = content.strip()[:_MAX_PDF_CHARS]
        if not content:
            raise IngestError("文本附件为空。")
        return RawItem(
            source_id=MANUAL_SOURCE_ID,
            source_type=SourceType.RSS,
            external_id=external_id,
            url=url,
            title=basename,
            summary=_clean(content)[:500],
            content=content,
        )

    return await _publish_ingest(
        f"feishu://file/{digest[:16]}/{safe_name}", make_item, db=db, settings=settings,
        router=router, vault=vault, embed_provider=embed_provider, content_external_id=external_id,
    )


async def ingest_file_bytes(
    data: bytes,
    filename: str,
    *,
    db: Database,
    settings: Settings,
    router: ModelRouter,
    vault: MarkdownVault | None = None,
    embed_provider: EmbeddingProvider | None = None,
) -> IngestResult:
    """Dispatch a document attachment to its format-specific ingest flow."""
    name = filename.strip().lower()
    if name.endswith(".pdf"):
        archive = ingest_pdf_bytes
    elif name.endswith(OFFICE_ATTACHMENT_SUFFIXES + LEGACY_OFFICE_SUFFIXES):
        archive = ingest_office_bytes
    elif name.endswith(_TEXT_ATTACHMENT_SUFFIXES):
        archive = ingest_text_bytes
    else:
        raise IngestError("目前支持 PDF、Office（.docx/.pptx/.xlsx）、TXT、Markdown（.md）和 CSV。")
    return await archive(
        data, filename, db=db, settings=settings, router=router, vault=vault,
        embed_provider=embed_provider,
    )


async def _publish_ingest(
    url: str,
    make_item: Callable[[str], Awaitable[RawItem]],
    *,
    db: Database,
    settings: Settings,
    router: ModelRouter,
    vault: MarkdownVault | None,
    embed_provider: EmbeddingProvider | None,
    content_external_id: str | None = None,
) -> IngestResult:
    vault = vault if vault is not None else MarkdownVault(settings.vault_dir)
    lock_key = (str(db.db_path.resolve()), content_external_id or url)
    async with _INGEST_LOCKS.setdefault(lock_key, asyncio.Lock()):
        if content_external_id:
            url = db.find_raw_item_url(MANUAL_SOURCE_ID, content_external_id) or url
        run_id = f"ingest-{uuid4().hex[:12]}"
        doc = db.find_note_by_url(url)
        already_exists = doc is not None
        if doc is None:
            item = await make_item(url)
            db.upsert_source(
                SourceConfig(
                    id=MANUAL_SOURCE_ID, name="Manual URL ingest", type=SourceType.RSS,
                    enabled=False,
                )
            )
            if content_external_id:
                raw_id, inserted = db.insert_raw_item(item, dedup_external_id=True)
                if not inserted:
                    existing_url = db.find_raw_item_url(MANUAL_SOURCE_ID, content_external_id)
                    if existing_url:
                        doc = db.find_note_by_url(existing_url)
                        already_exists = doc is not None
            else:
                raw_id, inserted = db.insert_raw_item(item)
            if raw_id is None:
                raise RuntimeError("Could not store the ingested source")
        if doc is None:
            cluster_id = db.prepare_ingest_cluster(raw_id, fetched=None if inserted else item)
            (doc,) = await run_synthesis(
                db,
                vault,
                router,
                cluster_ids=[cluster_id],
                run_id=run_id,
                settings=settings,
                provider=embed_provider,
                manual=True,
            )
        else:
            if not (vault.vault_dir / doc.vault_path).is_file():
                vault.write_note(doc)
            if doc.cluster_id is not None:
                row = db.get_cluster_representative(doc.cluster_id)
                if row and row["id"] == doc.raw_item_id and row["status"] == RawItemStatus.NEW:
                    db.mark_synthesized(row["id"], doc.cluster_id)

        indexed = 0
        if embed_provider is not None:
            indexed = await index_document_chunks(
                db, embed_provider, settings.embed_model, run_id=run_id, doc_ids=[doc.doc_id]
            )
        return IngestResult(doc, already_exists, indexed)

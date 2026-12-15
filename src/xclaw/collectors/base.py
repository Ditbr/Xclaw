"""Abstract base collector and shared parsing helpers."""

from __future__ import annotations

import asyncio
import gzip
import html
import random
import re
import zlib
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from io import BytesIO

import httpx

from xclaw.models import RawItem, SourceConfig

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
USER_AGENT = "xclaw/0.1.0 (+https://github.com/Ditbr/Xclaw)"
MAX_FEED_BYTES = 5 * 1024 * 1024


async def request_with_retry(
    request: Callable[[], Awaitable[httpx.Response]],
    *,
    retry_server_errors: bool = False,
) -> httpx.Response:
    """Retry transient transport errors and HTTP 429/503, optionally all 5xx responses."""
    for attempt in range(3):
        try:
            response = await request()
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
            if attempt == 2:
                raise
            retry_after = ""
        else:
            retryable = response.status_code in {429, 503} or (
                retry_server_errors and response.is_server_error
            )
            if not retryable or attempt == 2:
                response.raise_for_status()
                return response
            retry_after = response.headers.get("Retry-After", "").strip()

        delay = 2**attempt + random.uniform(0, 0.5)
        if retry_after.isascii() and retry_after.isdecimal():
            delay = max(delay, int(retry_after))
        elif retry_at := parse_datetime(retry_after):
            delay = max(delay, (retry_at - datetime.now(UTC)).total_seconds())
        await asyncio.sleep(delay)
    raise AssertionError("Unreachable retry state")


async def fetch_bounded_bytes(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers=None,
    params=None,
    follow_redirects: bool = True,
    max_bytes: int = MAX_FEED_BYTES,
    before_request: Callable[[], Awaitable[None]] | None = None,
) -> bytes:
    """Read an XML feed with a byte limit and retry transient request or read failures."""
    request_headers = httpx.Headers(headers)
    request_headers.setdefault("Accept-Encoding", "gzip, deflate")
    size_error = f"Feed response exceeds the {max_bytes} byte size limit"

    async def read(response: httpx.Response) -> httpx.Response:
        # Keep the bounded body of a 403 for the arXiv diagnostic.
        if not response.is_success and response.status_code != 403:
            return response
        length = response.headers.get("Content-Length", "").strip().lstrip("0")
        if length.isascii() and length.isdecimal() and (
            len(length) > len(str(max_bytes)) or int(length) > max_bytes
        ):
            raise ValueError(size_error)
        # HTTPX decompresses chunks before yielding them from aiter_bytes(). Read the wire
        # stream first and give the decompressor a separate output limit.
        headers = httpx.Headers(response.headers)
        encoding = headers.pop("Content-Encoding", "identity").strip().lower()
        if encoding not in {"identity", "gzip", "deflate"}:
            raise httpx.DecodingError("Unsupported feed content encoding", request=response.request)
        already_read = response.is_stream_consumed
        chunks = response.aiter_bytes() if already_read else response.aiter_raw()
        body = bytearray()
        async for chunk in chunks:
            if len(body) + len(chunk) > max_bytes:
                raise ValueError(size_error)
            body.extend(chunk)
        try:
            content = bytes(body) if already_read else _decode_feed(body, encoding, max_bytes)
        except (gzip.BadGzipFile, EOFError, zlib.error) as error:
            raise httpx.DecodingError(
                "Invalid compressed feed", request=response.request,
            ) from error
        if len(content) > max_bytes:
            raise ValueError(size_error)
        return httpx.Response(
            response.status_code, headers=headers, content=content, request=response.request,
        )

    async def request() -> httpx.Response:
        if before_request is not None:
            await before_request()
        # HTTPX automatically buffers redirect bodies when follow_redirects is enabled.
        async with client.stream(
            "GET", url, headers=request_headers, params=params, follow_redirects=False,
        ) as response:
            redirects = 0
            try:
                while follow_redirects and (next_request := response.next_request) is not None:
                    if redirects >= client.max_redirects:
                        raise httpx.TooManyRedirects(
                            "Exceeded maximum allowed redirects.", request=response.request,
                        )
                    await response.aclose()
                    response = await client.send(
                        next_request, stream=True, auth=None, follow_redirects=False,
                    )
                    redirects += 1
                return await read(response)
            finally:
                await response.aclose()

    return (await request_with_retry(request, retry_server_errors=True)).content


def _decode_feed(body: bytearray, encoding: str, max_bytes: int) -> bytes:
    if encoding == "gzip":
        with gzip.GzipFile(fileobj=BytesIO(body)) as stream:
            return stream.read(max_bytes + 1)
    if encoding == "deflate":
        decoder = zlib.decompressobj()
        try:
            content = decoder.decompress(body, max_bytes + 1)
        except zlib.error:
            # Some servers send raw DEFLATE instead of a zlib stream.
            decoder = zlib.decompressobj(-zlib.MAX_WBITS)
            content = decoder.decompress(body, max_bytes + 1)
        if len(content) <= max_bytes and not decoder.eof:
            raise zlib.error("Incomplete DEFLATE stream")
        return content
    return bytes(body)


def clean_text(raw: str | None) -> str:
    """Strip basic HTML tags, unescape entities, and normalize whitespace."""
    if not raw:
        return ""
    text = html.unescape(_TAG_RE.sub(" ", raw))
    return _WS_RE.sub(" ", text).strip()


def parse_datetime(value: str | None) -> datetime | None:
    """Parse ISO-8601 or RFC-2822 timestamps into UTC datetime."""
    if not value:
        return None
    raw = value.strip()
    if not raw:
        return None
    try:
        iso_candidate = raw.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except (TypeError, ValueError):
        return None


class BaseCollector(ABC):
    """Protocol for all async intelligence source collectors."""

    @abstractmethod
    async def fetch(
        self, source: SourceConfig, client: httpx.AsyncClient
    ) -> list[RawItem]:
        """Fetch and normalize items from the configured source."""

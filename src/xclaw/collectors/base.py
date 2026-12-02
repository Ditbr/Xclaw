"""Abstract base collector and shared parsing helpers."""

from __future__ import annotations

import asyncio
import html
import random
import re
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

from xclaw.models import RawItem, SourceConfig

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
USER_AGENT = "xclaw/0.1.0 (+https://github.com/Ditbr/Xclaw)"


async def request_with_retry(
    request: Callable[[], Awaitable[httpx.Response]],
) -> httpx.Response:
    """Retry transient transport errors and HTTP 429/503, honoring Retry-After."""
    for attempt in range(3):
        try:
            response = await request()
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
            if attempt == 2:
                raise
            retry_after = ""
        else:
            if response.status_code not in {429, 503} or attempt == 2:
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

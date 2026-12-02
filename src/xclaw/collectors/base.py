"""Abstract base collector and shared parsing helpers."""

from __future__ import annotations

import html
import re
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

from xclaw.models import RawItem, SourceConfig

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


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

"""Async arXiv Atom API collector."""

from __future__ import annotations

import asyncio
import re
import time
import xml.etree.ElementTree as ET

import httpx

from xclaw.collectors.base import (
    USER_AGENT,
    BaseCollector,
    clean_text,
    fetch_bounded_bytes,
    parse_datetime,
)
from xclaw.models import RawItem, SourceConfig, SourceType

ARXIV_API_URL = "https://export.arxiv.org/api/query"
ATOM_NS = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
ARXIV_REQUEST_INTERVAL = 3.0
_QUERY_SYNTAX = re.compile(r'"(?:\\.|[^"\\])*"|[()]|(?<![\w:-])(?:ANDNOT|AND|OR)(?![\w:-])')
_FIELD_PREFIX = re.compile(r"^[a-z]+:", re.IGNORECASE)


def _all_term(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'all:"{escaped}"'


def _legacy_query(query: str) -> str:
    """Add all: to bare expressions while preserving explicit fields and grouping."""

    def qualify(clause: str) -> str:
        term = clause.strip()
        if not term:
            return clause
        if _FIELD_PREFIX.match(term):
            qualified = term
        elif term.startswith('"') and term.endswith('"'):
            qualified = f"all:{term}"
        else:
            qualified = _all_term(term)
        start = len(clause) - len(clause.lstrip())
        return clause[:start] + qualified + clause[len(clause.rstrip()):]

    parts = []
    cursor = 0
    for match in _QUERY_SYNTAX.finditer(query):
        if match[0].startswith('"'):
            continue
        parts.extend((qualify(query[cursor:match.start()]), match[0]))
        cursor = match.end()
    parts.append(qualify(query[cursor:]))
    return "".join(parts)


class ArxivCollector(BaseCollector):
    """Fetch recent papers from arXiv Atom API."""

    def __init__(self) -> None:
        self._request_lock = asyncio.Lock()
        self._next_request_at = 0.0

    async def fetch(
        self, source: SourceConfig, client: httpx.AsyncClient
    ) -> list[RawItem]:
        categories: list[str] = list(source.params.get("categories", ["cs.AI"]))
        keywords = source.params.get("keywords", [])
        if not isinstance(keywords, list) or not all(isinstance(term, str) for term in keywords):
            raise ValueError("arXiv keywords must be a list of strings")
        query = str(source.params.get("query") or "").strip()
        max_results: int = int(source.params.get("max_results", 15))

        cat_expr = " OR ".join(f"cat:{c}" for c in categories)
        keyword_expr = " OR ".join(_all_term(term.strip()) for term in keywords if term.strip())
        query_expr = keyword_expr or _legacy_query(query)
        if cat_expr and query_expr:
            search_query = f"({cat_expr}) AND ({query_expr})"
        else:
            search_query = cat_expr or query_expr

        async def wait_for_request_slot() -> None:
            delay = self._next_request_at - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._next_request_at = time.monotonic() + ARXIV_REQUEST_INTERVAL

        try:
            async with self._request_lock:
                body = await fetch_bounded_bytes(
                    client,
                    ARXIV_API_URL,
                    headers={
                        "User-Agent": USER_AGENT,
                        "Accept": "application/atom+xml, application/xml;q=0.9",
                    },
                    params={
                        "search_query": search_query,
                        "start": 0,
                        "max_results": max_results,
                        "sortBy": "submittedDate",
                        "sortOrder": "descending",
                    },
                    follow_redirects=client.follow_redirects,
                    before_request=wait_for_request_slot,
                )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 403:
                raise
            summary = clean_text(exc.response.text[:1024])[:160] or "(empty body)"
            raise httpx.HTTPStatusError(
                f"arXiv API HTTP 403: {summary}. "
                "Check the configured proxy or outbound network. "
                "If it persists, report the response to arXiv support.",
                request=exc.request,
                response=exc.response,
            ) from exc
        return self._parse_atom(source.id, body)

    @staticmethod
    def _parse_atom(source_id: str, xml_text: str | bytes) -> list[RawItem]:
        root = ET.fromstring(xml_text)
        items: list[RawItem] = []

        for entry in root.findall("atom:entry", ATOM_NS):
            raw_id = (entry.findtext("atom:id", default="", namespaces=ATOM_NS) or "").strip()
            title = clean_text(entry.findtext("atom:title", default="", namespaces=ATOM_NS))
            summary = clean_text(entry.findtext("atom:summary", default="", namespaces=ATOM_NS))
            if raw_id.startswith(("http://arxiv.org/api/errors", "https://arxiv.org/api/errors")):
                raise ValueError(f"arXiv API error: {summary}")
            if not raw_id or not title:
                continue

            authors = [
                clean_text(a.findtext("atom:name", default="", namespaces=ATOM_NS))
                for a in entry.findall("atom:author", ATOM_NS)
            ]
            authors = [a for a in authors if a]

            tags = [
                c.attrib["term"]
                for c in entry.findall("atom:category", ATOM_NS)
                if c.attrib.get("term")
            ]

            pdf_url = ""
            for link in entry.findall("atom:link", ATOM_NS):
                is_pdf = (
                    link.attrib.get("title") == "pdf"
                    or link.attrib.get("type") == "application/pdf"
                )
                if is_pdf:
                    pdf_url = link.attrib.get("href", "")
                    break

            published = parse_datetime(
                entry.findtext("atom:published", default="", namespaces=ATOM_NS)
            )
            external_id = raw_id.rsplit("/", maxsplit=1)[-1]

            items.append(
                RawItem(
                    source_id=source_id,
                    source_type=SourceType.ARXIV,
                    external_id=external_id,
                    url=raw_id,
                    title=title,
                    summary=summary,
                    content=summary,
                    authors=authors,
                    tags=tags,
                    published_at=published,
                    extra={"pdf_url": pdf_url} if pdf_url else {},
                )
            )

        return items

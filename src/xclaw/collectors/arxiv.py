"""Async arXiv Atom API collector."""

from __future__ import annotations

import xml.etree.ElementTree as ET

import httpx

from xclaw.collectors.base import BaseCollector, clean_text, parse_datetime
from xclaw.models import RawItem, SourceConfig, SourceType

ARXIV_API_URL = "https://export.arxiv.org/api/query"
ATOM_NS = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}


class ArxivCollector(BaseCollector):
    """Fetch recent papers from arXiv Atom API."""

    async def fetch(
        self, source: SourceConfig, client: httpx.AsyncClient
    ) -> list[RawItem]:
        categories: list[str] = list(source.params.get("categories", ["cs.AI"]))
        query: str = str(source.params.get("query", "")).strip()
        max_results: int = int(source.params.get("max_results", 15))

        cat_expr = " OR ".join(f"cat:{c}" for c in categories)
        search_query = f"({cat_expr}) AND all:{query}" if query else cat_expr

        response = await client.get(
            ARXIV_API_URL,
            params={
                "search_query": search_query,
                "start": 0,
                "max_results": max_results,
                "sortBy": "submittedDate",
                "sortOrder": "descending",
            },
        )
        response.raise_for_status()
        return self._parse_atom(source.id, response.text)

    @staticmethod
    def _parse_atom(source_id: str, xml_text: str) -> list[RawItem]:
        root = ET.fromstring(xml_text)
        items: list[RawItem] = []

        for entry in root.findall("atom:entry", ATOM_NS):
            raw_id = (entry.findtext("atom:id", default="", namespaces=ATOM_NS) or "").strip()
            title = clean_text(entry.findtext("atom:title", default="", namespaces=ATOM_NS))
            summary = clean_text(entry.findtext("atom:summary", default="", namespaces=ATOM_NS))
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

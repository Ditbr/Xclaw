"""Async RSS 2.0 & Atom 1.0 feed collector using stdlib ElementTree."""

from __future__ import annotations

import xml.etree.ElementTree as ET

import httpx

from xclaw.collectors.base import BaseCollector, clean_text, fetch_bounded_bytes, parse_datetime
from xclaw.models import RawItem, SourceConfig, SourceType
from xclaw.network_policy import OutboundRoute


def _local_name(tag: str) -> str:
    return tag.rsplit("}", maxsplit=1)[-1].lower()


def _child_text(elem: ET.Element, *names: str) -> str:
    wanted = {n.lower() for n in names}
    for child in elem:
        if _local_name(child.tag) in wanted and child.text:
            return child.text.strip()
    return ""


class RSSCollector(BaseCollector):
    """Fetch and parse RSS 2.0 and Atom 1.0 feeds."""

    def __init__(self, *, timeout_seconds: float = 20.0, proxy_url: str = "") -> None:
        self._timeout_seconds = timeout_seconds
        self._proxy_url = proxy_url

    async def fetch(
        self, source: SourceConfig, client: httpx.AsyncClient,
        route: OutboundRoute | None = None,
    ) -> list[RawItem]:
        feed_url = str(source.params.get("url", "")).strip()
        if not feed_url:
            raise ValueError(f"RSS source '{source.id}' is missing params.url")
        max_items = int(source.params.get("max_items", 10))

        if source.public_url_only:
            from xclaw.pipeline.ingest import fetch_public_rss

            body = await fetch_public_rss(
                feed_url, timeout_seconds=self._timeout_seconds, proxy_url=self._proxy_url,
                route=route,
            )
            return self._parse_feed(source.id, body, max_items=max_items)

        body = await fetch_bounded_bytes(
            client, feed_url, headers={"User-Agent": "xclaw/0.1.0 (+https://github.com/xclaw)"},
        )
        return self._parse_feed(source.id, body, max_items=max_items)

    @staticmethod
    def _parse_feed(source_id: str, xml_text: str | bytes, max_items: int = 10) -> list[RawItem]:
        root = ET.fromstring(xml_text)
        root_name = _local_name(root.tag)
        if root_name == "feed":
            return RSSCollector._parse_atom(source_id, root, max_items)
        return RSSCollector._parse_rss(source_id, root, max_items)

    @staticmethod
    def _parse_rss(source_id: str, root: ET.Element, max_items: int) -> list[RawItem]:
        channel = next((c for c in root if _local_name(c.tag) == "channel"), root)
        items: list[RawItem] = []

        for elem in channel:
            if _local_name(elem.tag) != "item":
                continue
            title = clean_text(_child_text(elem, "title"))
            link = _child_text(elem, "link")
            guid = _child_text(elem, "guid") or link
            if not title or not link:
                continue

            raw_content = _child_text(elem, "encoded", "content", "description")
            raw_desc = _child_text(elem, "description") or raw_content
            summary = clean_text(raw_desc)[:600]
            content = clean_text(raw_content)

            author = clean_text(_child_text(elem, "author", "creator"))
            tags = [
                clean_text(c.text)
                for c in elem
                if _local_name(c.tag) == "category" and c.text and clean_text(c.text)
            ]
            published = parse_datetime(_child_text(elem, "pubdate", "date"))

            items.append(
                RawItem(
                    source_id=source_id,
                    source_type=SourceType.RSS,
                    external_id=guid,
                    url=link,
                    title=title,
                    summary=summary,
                    content=content,
                    authors=[author] if author else [],
                    tags=tags,
                    published_at=published,
                )
            )
            if len(items) >= max_items:
                break

        return items

    @staticmethod
    def _parse_atom(source_id: str, root: ET.Element, max_items: int) -> list[RawItem]:
        items: list[RawItem] = []

        for elem in root:
            if _local_name(elem.tag) != "entry":
                continue
            title = clean_text(_child_text(elem, "title"))
            entry_id = _child_text(elem, "id")

            link = ""
            for child in elem:
                if _local_name(child.tag) == "link":
                    rel = child.attrib.get("rel", "alternate")
                    href = child.attrib.get("href", "").strip()
                    if href and (rel == "alternate" or not link):
                        link = href
                        if rel == "alternate":
                            break
            if not title or not link:
                continue

            raw_content = _child_text(elem, "content", "summary")
            raw_summary = _child_text(elem, "summary") or raw_content
            summary = clean_text(raw_summary)[:600]
            content = clean_text(raw_content)

            authors: list[str] = []
            tags: list[str] = []
            for child in elem:
                cname = _local_name(child.tag)
                if cname == "author":
                    name = clean_text(_child_text(child, "name"))
                    if name:
                        authors.append(name)
                elif cname == "category":
                    term = (child.attrib.get("term") or child.attrib.get("label") or "").strip()
                    if term:
                        tags.append(term)

            published = parse_datetime(_child_text(elem, "published", "updated"))

            items.append(
                RawItem(
                    source_id=source_id,
                    source_type=SourceType.RSS,
                    external_id=entry_id or link,
                    url=link,
                    title=title,
                    summary=summary,
                    content=content,
                    authors=authors,
                    tags=tags,
                    published_at=published,
                )
            )
            if len(items) >= max_items:
                break

        return items
